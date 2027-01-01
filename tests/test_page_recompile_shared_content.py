# SPDX-License-Identifier: Apache-2.0
"""Shared content gets one page of its own (issue athenaeum#2589).

The grammar under test here -- the `shared:<group>` disposition and the
`shared-subject:<group>:<uid>` page action -- is deliberately NOT
model-facing (mirrors `ALIAS_MOVE_VERB`/`parse_alias_move`'s own precedent
in `athenaeum.page_recompile_plan`): the packaged `page_recompile_plan.md`
prompt teaches neither, so a model-authored plan can never carry one. Every
plan here is therefore constructed directly as a `RecompilePlan` dataclass,
the same "operator-authored or later-slice plan record" shape
`tests/test_page_recompile_cross_page.py::TestAC10ConservationAndTheLedger`
already uses for its own hand-built plans, rather than through
`validate_plan`'s model-payload parser.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum.cli import main
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.page_recompile import find_recompile_candidates, segment_page
from athenaeum.page_recompile_apply import write_apply
from athenaeum.page_recompile_plan import (
    SCOPE_CROSS_PAGE,
    PlanGroup,
    RecompilePlan,
    append_plan_record,
    page_content_hash,
    plan_page,
)
from athenaeum.page_recompile_queue import VERDICT_APPROVE, queue_plan_for_approval
from athenaeum.page_recompile_undo import UNDO_DIRECT, compute_undo, write_undo
from athenaeum.page_relations import read_relations
from athenaeum.page_settings import resolve_shared_content_page_type
from athenaeum.recall_service import _LinkNameIndex, _render_relation_lines
from athenaeum.storage import facade_for, load_config


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


_LEAD = "Acme builds widgets and has operated for over a decade.[^src-1]"
_SHARED = (
    "Rule A and Rule B are sequential, not competing: Rule A applies first, "
    "and Rule B only once Rule A's conditions are met.[^src-2]"
)
_BODY = (
    _LEAD
    + "\n\n## Relationship\n\n"
    + _SHARED
    + "\n\n[^src-1]: **Source:** doc-a\n[^src-2]: **Source:** doc-b\n"
)
_SUMMARY = "Acme is a widget maker with a long operating history.[^src-1]"

#: Keeps the AC3 parent-prose floor out of the way, same pin
#: `test_page_recompile_cross_page.py` uses.
_MIN_PARENT_CHARS: dict[str, Any] = {"min_parent_chars": 1}


def _config(*, shared_type: str | None) -> dict[str, Any]:
    librarian: dict[str, Any] = {"page_recompile": _MIN_PARENT_CHARS}
    if shared_type is not None:
        librarian["shared_content_page_type"] = shared_type
    return {"librarian": librarian}


def _unit_ids() -> list[str]:
    return [u.unit_id for u in segment_page(_BODY).units]


@pytest.fixture
def wiki(tmp_path: Path) -> Path:
    return tmp_path / "knowledge" / "wiki"


def _write_page(wiki: Path, *, uid: str, name: str, body: str, **extra: Any) -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    meta: dict[str, Any] = {"uid": uid, "type": "reference", "name": name, "access": "internal"}
    meta.update(extra)
    path = wiki / f"{uid}.md"
    path.write_text(render_frontmatter(meta) + "\n" + body, encoding="utf-8")
    return path


def _seed(wiki: Path) -> tuple[Path, Path, Path]:
    """The recompiled SOURCE page and its two existing SUBJECT pages."""
    source = _write_page(wiki, uid="page0001", name="Acme", body=_BODY)
    subject_a = _write_page(
        wiki, uid="subjecta1", name="Rule A", body="Rule A is a pricing rule.\n"
    )
    subject_b = _write_page(
        wiki, uid="subjectb1", name="Rule B", body="Rule B is a discount rule.\n"
    )
    return source, subject_a, subject_b


def _shared_plan(
    wiki: Path, *, subject_uids: list[str], group_key: str = "g1"
) -> tuple[RecompilePlan, str]:
    ids = _unit_ids()
    plan = RecompilePlan(
        uid="page0001",
        content_hash=page_content_hash(_BODY),
        dispositions=(
            (ids[0], "parent"),
            (ids[1], f"shared:{group_key}"),
        ),
        groups=(
            PlanGroup(
                key=group_key,
                name="Rule A / Rule B Relationship",
                description="How Rule A and Rule B relate to each other.",
                confidence=0.9,
            ),
        ),
        merges=(),
        page_actions=tuple(f"shared-subject:{group_key}:{uid}" for uid in subject_uids),
        summary=_SUMMARY,
        scope=SCOPE_CROSS_PAGE,
        issues=(),
        verified=None,
    )
    plan_id = append_plan_record(plan, _wiki_store(wiki))
    queue_plan_for_approval(_wiki_store(wiki), plan_id=plan_id, plan=plan, outline={})
    return plan, plan_id


def _read_meta(path: Path) -> dict[str, Any]:
    meta, _body = parse_frontmatter(path.read_text(encoding="utf-8"))
    assert isinstance(meta, dict)
    return meta


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _init_git_repo(root: Path) -> None:
    """A REAL git repository with a pre-apply commit -- the same shape
    `tests/test_page_recompile_cross_page.py`/`test_page_recompile_undo.py`
    use, and for the same reason: a direct undo reads the PRE-image out of
    a real git blob, so only a real commit before the apply makes one
    readable at all."""
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-b", "develop")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "seed")


# ---------------------------------------------------------------------------
# AC2: the config resolver itself. Mechanism, not policy -- nothing
# declared leaves the value empty, which every caller treats as "off".
# ---------------------------------------------------------------------------


class TestResolveSharedContentPageType:
    def test_nothing_declared_is_empty(self) -> None:
        assert resolve_shared_content_page_type(None) == ""
        assert resolve_shared_content_page_type({}) == ""
        assert resolve_shared_content_page_type({"librarian": {}}) == ""

    def test_a_declared_type_is_read(self) -> None:
        config = {"librarian": {"shared_content_page_type": "relationship"}}
        assert resolve_shared_content_page_type(config) == "relationship"

    def test_whitespace_is_stripped(self) -> None:
        config = {"librarian": {"shared_content_page_type": "  relationship  "}}
        assert resolve_shared_content_page_type(config) == "relationship"

    def test_malformed_values_fail_to_off(self) -> None:
        assert resolve_shared_content_page_type({"librarian": "not-a-dict"}) == ""
        bad_type_config = {"librarian": {"shared_content_page_type": 7}}
        assert resolve_shared_content_page_type(bad_type_config) == ""
        assert resolve_shared_content_page_type("not-a-dict") == ""  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# AC1: the mechanism -- content shared by two or more distinct subjects
# routes to one new page, which records those subjects, and each subject
# page gets a link to it.
# ---------------------------------------------------------------------------


class TestAC1SharedPageRouting:
    def test_one_new_page_is_created_and_both_subjects_link_to_it(self, wiki: Path) -> None:
        _source, subject_a, subject_b = _seed(wiki)
        _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])

        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok, (outcome.reason, outcome.issues)
        assert not outcome.post_write_issues, outcome.post_write_issues
        assert len(outcome.created_uids) == 1
        shared_uid = outcome.created_uids[0]
        assert shared_uid not in {"page0001", "subjecta1", "subjectb1"}

        shared_meta = _read_meta(
            next(p for p in wiki.glob("*.md") if _read_meta(p).get("uid") == shared_uid)
        )
        assert shared_meta["type"] == "reference"
        assert shared_meta["name"] == "Rule A / Rule B Relationship"

        meta_a = _read_meta(subject_a)
        meta_b = _read_meta(subject_b)
        rel_a = read_relations(meta_a)
        rel_b = read_relations(meta_b)
        assert rel_a.parent is not None and rel_a.parent.uid == shared_uid
        assert rel_b.parent is not None and rel_b.parent.uid == shared_uid

        # The shared page itself records BOTH subjects, via the parent/child
        # relation issue athenaeum#2535 shipped, via="fold".
        shared_related = shared_meta.get("related") or []
        shared_children = {row["uid"]: row["via"] for row in shared_related}
        assert shared_children == {"subjecta1": "fold", "subjectb1": "fold"}

    def test_the_shared_text_is_not_copied_onto_either_subject_page(self, wiki: Path) -> None:
        _source, subject_a, subject_b = _seed(wiki)
        _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])

        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok, (outcome.reason, outcome.issues)

        _meta_a, body_a = parse_frontmatter(subject_a.read_text(encoding="utf-8"))
        _meta_b, body_b = parse_frontmatter(subject_b.read_text(encoding="utf-8"))
        assert "sequential, not competing" not in body_a
        assert "sequential, not competing" not in body_b

        shared_uid = outcome.created_uids[0]
        shared_path = next(p for p in wiki.glob("*.md") if _read_meta(p).get("uid") == shared_uid)
        _shared_meta, shared_body = parse_frontmatter(shared_path.read_text(encoding="utf-8"))
        assert "sequential, not competing" in shared_body


# ---------------------------------------------------------------------------
# AC2: mechanism, not policy -- with nothing declared, behaviour is
# unchanged. The SAME plan that mints a shared page above instead leaves
# its content on the recompiled page when the knob is unset.
# ---------------------------------------------------------------------------


class TestAC2DefaultOffLeavesBehaviourUnchanged:
    def test_nothing_declared_downgrades_to_an_ordinary_child_group(self, wiki: Path) -> None:
        """With the knob unset, `shared:<group>` downgrades to `child:<group>`
        -- a "re-planned without it" fallback.
        That means a normal split sub-page of the SOURCE page is created
        (`child:<group>` has always meant that, with or without this
        issue), but neither subject page is touched at all: no relation is
        set on subject A or subject B, and neither carries the shared
        text. The thing AC2 actually guards against -- a plan silently
        linking the two UNRELATED subject pages together, or minting a
        page typed by a config value nobody set -- never happens."""
        _source, subject_a, subject_b = _seed(wiki)
        _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])

        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type=None),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok, (outcome.reason, outcome.issues)
        assert len(outcome.created_uids) == 1
        split_uid = outcome.created_uids[0]

        split_path = next(p for p in wiki.glob("*.md") if _read_meta(p).get("uid") == split_uid)
        split_meta = _read_meta(split_path)
        _split_meta, split_body = parse_frontmatter(split_path.read_text(encoding="utf-8"))
        assert "sequential, not competing" in split_body
        # A plain split child of the SOURCE page, via="split" -- not a
        # shared page, and not linked to either subject.
        assert read_relations(split_meta).parent is not None
        assert read_relations(split_meta).parent.uid == "page0001"

        meta_a = _read_meta(subject_a)
        meta_b = _read_meta(subject_b)
        assert read_relations(meta_a).parent is None
        assert read_relations(meta_b).parent is None
        _meta_a, body_a = parse_frontmatter(subject_a.read_text(encoding="utf-8"))
        _meta_b, body_b = parse_frontmatter(subject_b.read_text(encoding="utf-8"))
        assert "sequential, not competing" not in body_a
        assert "sequential, not competing" not in body_b


# ---------------------------------------------------------------------------
# AC3: recall and listings show the link -- through the EXISTING surface
# issue athenaeum#2538 built for the parent/child relation generally, not a
# new rendering path.
# ---------------------------------------------------------------------------


class TestAC3RecallShowsTheLink:
    def test_the_subject_hit_renders_a_parent_line_naming_the_shared_page(
        self, wiki: Path
    ) -> None:
        _source, subject_a, _subject_b = _seed(wiki)
        _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])
        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok, (outcome.reason, outcome.issues)
        shared_uid = outcome.created_uids[0]

        fm_a = _read_meta(subject_a)
        lines, rendered_uids = _render_relation_lines(
            fm_a,
            names=_LinkNameIndex(_wiki_store(wiki)),
            enforce_recallable=False,
            config=None,
            sub_pages_cap=10,
        )
        assert f"**Parent:** {shared_uid}" in lines
        assert shared_uid in rendered_uids

    def test_the_shared_page_hit_renders_a_sub_pages_line_naming_both_subjects(
        self, wiki: Path
    ) -> None:
        _source, _subject_a, _subject_b = _seed(wiki)
        _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])
        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok, (outcome.reason, outcome.issues)
        shared_uid = outcome.created_uids[0]
        shared_path = next(p for p in wiki.glob("*.md") if _read_meta(p).get("uid") == shared_uid)

        fm_shared = _read_meta(shared_path)
        lines, rendered_uids = _render_relation_lines(
            fm_shared,
            names=_LinkNameIndex(_wiki_store(wiki)),
            enforce_recallable=False,
            config=None,
            sub_pages_cap=10,
        )
        assert "**Sub-pages:**" in lines
        assert "subjecta1" in rendered_uids
        assert "subjectb1" in rendered_uids


# ---------------------------------------------------------------------------
# AC4: the required counter-example -- content concerning only ONE subject
# stays on that subject's page, never a shared page of its own.
# ---------------------------------------------------------------------------


class TestAC4SingleSubjectCounterExample:
    def test_a_lone_named_subject_refuses_rather_than_minting_a_page(self, wiki: Path) -> None:
        _source, _subject_a, _subject_b = _seed(wiki)
        _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1"])

        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok is False
        assert [i.code for i in outcome.issues] == ["shared-group-too-few-subjects"]

    def test_ordinary_single_subject_content_still_just_moves(self, wiki: Path) -> None:
        """The existing, unaffected path: content naming one subject uses
        `move:<uid>` (never `shared:<group>`) and lands on that subject's
        own page exactly as it did before this issue -- the shared-content
        mechanism never enters the picture."""
        _source, subject_a, _subject_b = _seed(wiki)
        ids = _unit_ids()
        plan = RecompilePlan(
            uid="page0001",
            content_hash=page_content_hash(_BODY),
            dispositions=((ids[0], "parent"), (ids[1], "move:subjecta1")),
            groups=(),
            merges=(),
            page_actions=(),
            summary=_SUMMARY,
            scope=SCOPE_CROSS_PAGE,
            issues=(),
            verified=None,
        )
        plan_id = append_plan_record(plan, _wiki_store(wiki))
        queue_plan_for_approval(_wiki_store(wiki), plan_id=plan_id, plan=plan, outline={})

        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok, (outcome.reason, outcome.issues)
        assert outcome.created_uids == ()
        _meta_a, body_a = parse_frontmatter(subject_a.read_text(encoding="utf-8"))
        assert "sequential, not competing" in body_a
        assert read_relations(_read_meta(subject_a)).parent is None


# ---------------------------------------------------------------------------
# Regression (Seer finding, HIGH, on PR athenaeum#2640, reviewing issue
# athenaeum#2589): the shared page's LEDGER record must store its
# POST-attach content hash, not the pre-attach one `standalone.text`
# carries in memory -- otherwise `page_recompile_undo` compares the
# shared page's real (post-attach) on-disk hash against a hash that was
# always going to differ, and a direct undo queues itself as
# "page_changed_since_apply" on a page nothing external ever touched.
# ---------------------------------------------------------------------------


class TestSharedPageUndoRecordsThePostAttachHash:
    def test_a_minted_shared_page_undoes_directly(self, wiki: Path) -> None:
        knowledge = wiki.parent
        _source, _subject_a, _subject_b = _seed(wiki)
        _init_git_repo(knowledge)

        _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])
        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok, (outcome.reason, outcome.issues)
        assert not outcome.post_write_issues, outcome.post_write_issues
        shared_uid = outcome.created_uids[0]

        # The failure mode BEFORE the fix, made explicit: the shared
        # page's own CURRENT on-disk hash differs from the recorded
        # pre-attach render, because `set_relation` appended its Sub-pages
        # block afterward.
        shared_path = next(p for p in wiki.glob("*.md") if _read_meta(p).get("uid") == shared_uid)
        _shared_meta, shared_body = parse_frontmatter(shared_path.read_text(encoding="utf-8"))

        # The real undo path -- this is what settles it, not a hash
        # comparison in isolation.
        computed = compute_undo(_wiki_store(wiki), plan_id=plan_id)
        assert computed.action == UNDO_DIRECT, (computed.action, computed.reason, computed.blocked)
        assert computed.blocked == ()

        result = write_undo(_wiki_store(wiki), plan_id=plan_id)
        assert result.action == UNDO_DIRECT, (result.action, result.reason, result.blocked)
        assert shared_uid in result.deleted_uids
        assert set(result.restored_uids) == {"page0001", "subjecta1", "subjectb1"}
        assert not shared_path.exists()


# ---------------------------------------------------------------------------
# Regression (Seer finding, LOW, on PR athenaeum#2640): `shared_order` must
# count as content that left the parent, the same as `standalone_order`,
# so a plan whose only cross-page action is `shared:<group>` can still
# clear a stale `needs_split` flag once the parent shrinks under
# threshold.
# ---------------------------------------------------------------------------


class TestSharedGroupClearsStaleNeedsSplitFlag:
    def test_a_shared_only_plan_clears_needs_split(self, wiki: Path) -> None:
        source = _write_page(wiki, uid="page0001", name="Acme", body=_BODY, needs_split=True)
        _write_page(wiki, uid="subjecta1", name="Rule A", body="Rule A is a pricing rule.\n")
        _write_page(wiki, uid="subjectb1", name="Rule B", body="Rule B is a discount rule.\n")
        assert _read_meta(source).get("needs_split") is True

        _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])
        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok, (outcome.reason, outcome.issues)

        assert "needs_split" not in _read_meta(source)


# ---------------------------------------------------------------------------
# Regression (Seer finding, MEDIUM, on PR athenaeum#2640): the per-subject
# pre-check must account for a subject a DIFFERENT shared group in the
# SAME plan already claimed, not only the on-disk snapshot taken before
# this apply's first write.
# ---------------------------------------------------------------------------

_LEAD2 = "Acme builds widgets.[^src-1]"
_SHARED_AB = "Rule A and Rule B are sequential, not competing.[^src-2]"
_SHARED_AC = "Rule A and Rule C overlap in scope but never conflict.[^src-3]"
_BODY2 = (
    _LEAD2
    + "\n\n## Relationship AB\n\n"
    + _SHARED_AB
    + "\n\n## Relationship AC\n\n"
    + _SHARED_AC
    + "\n\n[^src-1]: **Source:** doc-a\n[^src-2]: **Source:** doc-b\n[^src-3]: **Source:** doc-c\n"
)
_SUMMARY2 = "Acme is a widget maker.[^src-1]"


def _two_group_plan(
    wiki: Path, *, second_group_subjects: list[str]
) -> tuple[RecompilePlan, str]:
    """Two `shared:<group>` dispositions in ONE plan: `g1` always claims
    subject A and B; `g2` claims whichever subjects the caller names (so a
    test can make the SAME uid appear in both groups, or keep them
    disjoint)."""
    ids = [u.unit_id for u in segment_page(_BODY2).units]
    page_actions = ["shared-subject:g1:subjecta1", "shared-subject:g1:subjectb1"]
    page_actions += [f"shared-subject:g2:{uid}" for uid in second_group_subjects]
    plan = RecompilePlan(
        uid="page0001",
        content_hash=page_content_hash(_BODY2),
        dispositions=((ids[0], "parent"), (ids[1], "shared:g1"), (ids[2], "shared:g2")),
        groups=(
            PlanGroup(
                key="g1", name="Rule A / Rule B Relationship", description="", confidence=0.9
            ),
            PlanGroup(
                key="g2", name="Rule A / Rule C Relationship", description="", confidence=0.9
            ),
        ),
        merges=(),
        page_actions=tuple(page_actions),
        summary=_SUMMARY2,
        scope=SCOPE_CROSS_PAGE,
        issues=(),
        verified=None,
    )
    plan_id = append_plan_record(plan, _wiki_store(wiki))
    queue_plan_for_approval(_wiki_store(wiki), plan_id=plan_id, plan=plan, outline={})
    return plan, plan_id


def _seed_three_subjects(wiki: Path) -> tuple[Path, Path, Path, Path]:
    source = _write_page(wiki, uid="page0001", name="Acme", body=_BODY2)
    subject_a = _write_page(wiki, uid="subjecta1", name="Rule A", body="Rule A text.\n")
    subject_b = _write_page(wiki, uid="subjectb1", name="Rule B", body="Rule B text.\n")
    subject_c = _write_page(wiki, uid="subjectc1", name="Rule C", body="Rule C text.\n")
    return source, subject_a, subject_b, subject_c


class TestTwoSharedGroupsClaimingTheSameSubject:
    def test_an_overlapping_subject_refuses_the_whole_plan(self, wiki: Path) -> None:
        """subjecta1 is named by BOTH g1 and g2 -- refused up front, and
        NOTHING is written (not even the first group's shared page)."""
        _seed_three_subjects(wiki)
        _plan, plan_id = _two_group_plan(wiki, second_group_subjects=["subjecta1", "subjectc1"])

        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok is False
        assert [i.code for i in outcome.issues] == ["shared-subject-claimed-by-another-group"]
        assert outcome.created_uids == ()
        # Confirms "nothing written": the wiki carries only the four seed
        # pages, no shared page for EITHER group landed on disk.
        assert sorted(p.stem for p in wiki.glob("*.md")) == [
            "page0001",
            "subjecta1",
            "subjectb1",
            "subjectc1",
        ]

    def test_two_disjoint_shared_groups_in_one_plan_both_succeed(self, wiki: Path) -> None:
        """The negative control: g1 claims A/B, g2 claims A's sibling C
        plus a FOURTH, disjoint subject -- no uid is named by both groups,
        so this is the ordinary, unaffected case and both pages land."""
        source, _subject_a, _subject_b, subject_c = _seed_three_subjects(wiki)
        subject_d = _write_page(wiki, uid="subjectd1", name="Rule D", body="Rule D text.\n")
        _plan, plan_id = _two_group_plan(
            wiki, second_group_subjects=["subjectc1", "subjectd1"]
        )

        outcome = write_apply(
            _wiki_store(wiki),
            plan_id=plan_id,
            config=_config(shared_type="reference"),
            verdict=VERDICT_APPROVE,
        )
        assert outcome.ok, (outcome.reason, outcome.issues)
        assert len(outcome.created_uids) == 2

        from athenaeum.page_relations import read_relations as _read_relations

        assert _read_relations(_read_meta(subject_c)).parent is not None
        assert _read_relations(_read_meta(subject_d)).parent is not None
        assert (
            _read_relations(_read_meta(subject_c)).parent.uid
            == _read_relations(_read_meta(subject_d)).parent.uid
        )


_VAULT = {
    "backing_store": "markdown",
    "surface_root": "vault",
    "sensitive": True,
    "corpus_policy": {"embedded": False, "recallable": False, "merge_eligible": False},
}


def _split_plan(store) -> str:
    ids = _unit_ids()
    plan = RecompilePlan(
        uid="page0001",
        content_hash=page_content_hash(_BODY),
        dispositions=((ids[0], "parent"), (ids[1], "child:g1")),
        groups=(
            PlanGroup(key="g1", name="Private Part", description="Kept apart.", confidence=0.9),
        ),
        merges=(),
        page_actions=(),
        summary=_SUMMARY,
        scope=SCOPE_CROSS_PAGE,
        issues=(),
        verified=None,
    )
    plan_id = append_plan_record(plan, store)
    queue_plan_for_approval(store, plan_id=plan_id, plan=plan, outline={})
    return plan_id


def _kept_private(how: str) -> dict:
    """A configuration that keeps the seeded page's own type in a private place."""
    config = _config(shared_type=None)
    if how == "routes-excluded":
        config["storage"] = {"routes": [{"page_type": "reference", "to": ["excluded"]}]}
        return config
    config["storage"] = {"adapters": {"vault": _VAULT}}
    if how == "routes-vault":
        config["storage"]["routes"] = [{"page_type": "reference", "to": ["vault"]}]
    else:
        config["privacy"] = {
            "rules": [
                {"name": "kept", "select": {"page_type": "reference"}, "to": {"store": "vault"}}
            ]
        }
    return config


class _NoModel:
    @property
    def messages(self):
        raise AssertionError("the model was asked about a page that is to move")


@pytest.mark.parametrize("how", ["routes-vault", "routes-excluded", "rule"])
class TestAPageThatBelongsInAPrivatePlace:
    def _start(self, wiki: Path, how: str):
        source, _subject_a, _subject_b = _seed(wiki)
        (wiki.parent / "athenaeum.yaml").write_text(
            yaml.safe_dump(_kept_private(how)), encoding="utf-8"
        )
        _init_git_repo(wiki.parent)
        config = load_config(wiki.parent)
        return source, config, facade_for(wiki.parent, config)

    def test_it_is_not_planned(self, wiki: Path, how: str) -> None:
        _source, config, store = self._start(wiki, how)

        result = plan_page(store=store, uid="page0001", client=_NoModel(), config=config)

        assert result.plan is None
        assert result.error.startswith("belongs-in-a-private-place")
        assert "move-private" in result.error
        assert not (wiki / "_page_recompiles.jsonl").exists()

    def test_an_earlier_plan_is_not_applied(self, wiki: Path, how: str) -> None:
        source, config, store = self._start(wiki, how)
        plan_id = _split_plan(store)
        before = source.read_text(encoding="utf-8")

        outcome = write_apply(store, plan_id=plan_id, config=config, verdict=VERDICT_APPROVE)

        assert not outcome.ok
        assert [i.code for i in outcome.issues] == ["belongs-in-a-private-place"]
        assert source.read_text(encoding="utf-8") == before
        assert not list(wiki.parent.rglob("*private-part*.md"))

    def test_it_is_no_candidate(self, wiki: Path, how: str) -> None:
        _source, config, store = self._start(wiki, how)
        config.setdefault("librarian", {})["page_size_threshold_chars"] = 10

        scan = find_recompile_candidates(store, config)

        assert "page0001" not in [c.uid for c in scan.candidates]
        assert "belongs-in-a-private-place" in [b.reason for b in scan.blocked]


def test_a_split_names_no_private_sub_page_on_its_parent(wiki: Path) -> None:
    # A sub-page is given `access: internal` where its parent has no label, so a rule
    # for that label selects the sub-page and not the parent.
    source, _subject_a, _subject_b = _seed(wiki)
    source.write_text(
        source.read_text(encoding="utf-8").replace("access: internal\n", ""), encoding="utf-8"
    )
    config = _config(shared_type=None)
    config["storage"] = {"adapters": {"vault": _VAULT}}
    config["privacy"] = {
        "rules": [{"name": "kept", "select": {"label": "internal"}, "to": {"store": "vault"}}]
    }
    (wiki.parent / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    _init_git_repo(wiki.parent)
    config = load_config(wiki.parent)
    store = facade_for(wiki.parent, config)
    plan_id = _split_plan(store)

    outcome = write_apply(store, plan_id=plan_id, config=config, verdict=VERDICT_APPROVE)

    assert outcome.ok, (outcome.reason, outcome.issues)
    assert [i.code for i in outcome.post_write_issues] == ["sub-page-not-listed"]
    (sub_page,) = (wiki.parent / "vault").rglob("*.md")
    meta = _read_meta(sub_page)
    assert meta["parent"] == "page0001"
    written = source.read_text(encoding="utf-8")
    for told in ("Private Part", "Kept apart.", "Sub-pages", str(meta["uid"])):
        assert told not in written


def _label_split(wiki: Path):
    """A split whose sub-page goes to a private place and whose parent stays in the wiki."""
    source, _subject_a, _subject_b = _seed(wiki)
    source.write_text(
        source.read_text(encoding="utf-8").replace("access: internal\n", ""), encoding="utf-8"
    )
    config = _config(shared_type=None)
    config["storage"] = {"adapters": {"vault": _VAULT}}
    config["privacy"] = {
        "rules": [{"name": "kept", "select": {"label": "internal"}, "to": {"store": "vault"}}]
    }
    (wiki.parent / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    _init_git_repo(wiki.parent)
    config = load_config(wiki.parent)
    store = facade_for(wiki.parent, config)
    plan_id = _split_plan(store)
    outcome = write_apply(store, plan_id=plan_id, config=config, verdict=VERDICT_APPROVE)
    assert outcome.ok, (outcome.reason, outcome.issues)
    (sub_page,) = (wiki.parent / "vault").rglob("*.md")
    return config, store, plan_id, sub_page


def test_the_question_about_an_undo_says_nothing_of_a_private_page(wiki: Path) -> None:
    config, store, plan_id, sub_page = _label_split(wiki)
    uid = str(_read_meta(sub_page)["uid"])
    sub_page.write_text(sub_page.read_text(encoding="utf-8") + "\nA later word.\n")

    outcome = write_undo(store, plan_id=plan_id, config=config)

    assert outcome.action == "queued"
    asked = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
    assert "A page in a private place" in asked
    for told in (uid, sub_page.name, "Private Part", "A later word", "vault/"):
        assert told not in asked


def test_the_owner_can_list_the_sub_pages_in_a_private_place(wiki: Path, capsys) -> None:
    _config_, _store, _plan_id, sub_page = _label_split(wiki)
    uid = str(_read_meta(sub_page)["uid"])

    assert main(["recompile", "list", "--applied", "--path", str(wiki.parent)]) == 0

    assert f"new pages in a private place: {uid}" in capsys.readouterr().out


def test_status_finds_an_old_parent_that_names_a_private_sub_page(wiki: Path) -> None:
    from athenaeum.status import format_status, status

    config, store, _plan_id, sub_page = _label_split(wiki)
    clean = status(store)
    assert (clean["pages_naming_private"], clean["pages_naming_private_count"]) == ([], 0)
    assert "names a page in a private place" not in format_status(clean)
    uid = _read_meta(sub_page)["uid"]
    row = {"uid": uid, "role": "child", "via": "split"}
    parent = _write_page(wiki, uid="aa00aa00", name="Old parent", body="Text.\n", related=[row])
    gone = {"uid": "ffffffff", "role": "child", "via": "split"}
    _write_page(wiki, uid="bb00bb00", name="Lost child", body="Text.\n", related=[gone])

    found = status(store)
    assert found["pages_naming_private"] == [parent.name]
    shown = format_status(found)
    assert "names a page in a private place: 1" in shown and parent.name in shown
    assert uid not in shown
    # Without a scan the kept count is shown, and no page name.
    kept = status(store, scan=False)
    assert (kept["pages_naming_private"], kept["pages_naming_private_count"]) == (None, 1)
    assert "names a page in a private place: 1" in format_status(kept)


def test_status_says_when_a_private_place_cannot_be_asked(
    wiki: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum import status as status_mod
    from athenaeum import storage

    def away(*_args: Any) -> None:
        raise storage.PrivateStoreAway("not there")

    _config_, store, _plan_id, sub_page = _label_split(wiki)
    row = {"uid": _read_meta(sub_page)["uid"], "role": "child", "via": "split"}
    _write_page(wiki, uid="aa00aa00", name="Old parent", body="Text.\n", related=[row])
    monkeypatch.setattr(storage, "private_page_with", away)
    with caplog.at_level(logging.WARNING):
        info = status_mod.status(store)
    assert info["pages_naming_private_count"] is None
    assert "were not counted" in caplog.text


@pytest.mark.parametrize("how", ["routes-vault", "routes-excluded", "rule"])
def test_the_nightly_and_status_count_a_page_that_belongs_in_a_private_place(
    wiki: Path, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    from athenaeum.page_recompile_nightly import run_nightly_page_recompile
    from athenaeum.status import status

    source, _subject_a, _subject_b = _seed(wiki)
    source.write_text(
        source.read_text(encoding="utf-8").replace("---\n", "---\nneeds_split: true\n", 1),
        encoding="utf-8",
    )
    (wiki.parent / "athenaeum.yaml").write_text(
        yaml.safe_dump(_kept_private(how)), encoding="utf-8"
    )
    config = load_config(wiki.parent)
    store = facade_for(wiki.parent, config)
    with caplog.at_level(logging.WARNING):
        summary = run_nightly_page_recompile(store, client=_NoModel(), config=config)
    assert summary.to_dict()["private_place"] == 1
    said = [r.getMessage() for r in caplog.records if "belong in a private place" in r.getMessage()]
    assert len(said) == 1 and "1 large page(s)" in said[0]
    reasons = status(store)["page_recompile"]["blocked_by_reason"]
    assert reasons["belongs-in-a-private-place"] == 1


def test_a_location_whose_folder_is_not_there_yet_is_not_private(wiki: Path) -> None:
    source, _subject_a, _subject_b = _seed(wiki)
    config = _config(shared_type=None)
    config["storage"] = {
        "routes": [{"page_type": "reference", "to": ["shelf"]}],
        "adapters": {
            "shelf": {
                "backing_store": "markdown",
                "surface_root": "shelf",
                "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
            }
        },
    }
    (wiki.parent / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    _init_git_repo(wiki.parent)
    config = load_config(wiki.parent)
    store = facade_for(wiki.parent, config)
    plan_id = _split_plan(store)

    outcome = write_apply(store, plan_id=plan_id, config=config, verdict=VERDICT_APPROVE)

    assert outcome.ok, (outcome.reason, outcome.issues)
    assert not outcome.post_write_issues
    assert "Private Part" in source.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# athenaeum#4535: a shared page routed to a private store gets no link, and
# the apply says so instead of trying and being refused.
# ---------------------------------------------------------------------------


class TestASharedPageInAPrivateStore:
    def test_no_link_is_written_and_the_outcome_says_so(
        self, wiki: Path, capsys
    ) -> None:
        source, subject_a, subject_b = _seed(wiki)
        config = _config(shared_type="concept")
        config["privacy"] = {
            "rules": [
                {
                    "name": "secrets",
                    "select": {"page_type": "concept"},
                    "to": {"store": "private-vault"},
                }
            ]
        }
        config["storage"] = {
            "adapters": {
                "private-vault": {
                    "backing_store": "markdown",
                    "surface_root": "private-vault",
                    "sensitive": True,
                    "corpus_policy": {
                        "embedded": False,
                        "recallable": False,
                        "merge_eligible": False,
                    },
                }
            }
        }
        (wiki.parent / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        _init_git_repo(wiki.parent)
        config = load_config(wiki.parent)
        before = (subject_a.read_bytes(), subject_b.read_bytes())
        _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])

        outcome = write_apply(
            facade_for(wiki.parent, config),
            plan_id=plan_id,
            config=config,
            verdict=VERDICT_APPROVE,
        )

        assert outcome.ok, outcome.reason
        assert [i.code for i in outcome.post_write_issues] == ["shared-page-not-linked"]
        (shared,) = (wiki.parent / "private-vault").rglob("*.md")
        assert "Rule A and Rule B" in shared.read_text(encoding="utf-8")
        assert (subject_a.read_bytes(), subject_b.read_bytes()) == before
        assert "Relationship" not in source.read_text(encoding="utf-8")
        uid = str(_read_meta(shared)["uid"])
        assert main(["recompile", "list", "--applied", "--path", str(wiki.parent)]) == 0
        assert f"new pages in a private place: {uid}" in capsys.readouterr().out


def test_a_location_whose_folder_is_not_there_yet_still_gets_the_links(wiki: Path) -> None:
    source, subject_a, subject_b = _seed(wiki)
    config = _config(shared_type="concept")
    config["storage"] = {
        "routes": [{"page_type": "concept", "to": ["shelf"]}],
        "adapters": {
            "shelf": {
                "backing_store": "markdown",
                "surface_root": "shelf",
                "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
            }
        },
    }
    (wiki.parent / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    _init_git_repo(wiki.parent)
    config = load_config(wiki.parent)
    store = facade_for(wiki.parent, config)
    _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])

    outcome = write_apply(store, plan_id=plan_id, config=config, verdict=VERDICT_APPROVE)

    assert outcome.ok, (outcome.reason, outcome.issues)
    assert not outcome.post_write_issues
    for subject in (subject_a, subject_b):
        assert "parent:" in subject.read_text(encoding="utf-8")


@pytest.mark.parametrize("inside", ["wiki", "shelf"])
def test_a_private_folder_inside_a_read_one_is_private(wiki: Path, inside: str) -> None:
    _source, subject_a, subject_b = _seed(wiki)
    config = _config(shared_type="concept")
    config["storage"] = {
        "routes": [{"page_type": "concept", "to": ["vault"]}],
        "adapters": {
            "shelf": {
                "backing_store": "markdown",
                "surface_root": "shelf",
                "corpus_policy": {"embedded": True, "recallable": True, "merge_eligible": True},
            },
            "vault": {
                "backing_store": "markdown",
                "surface_root": f"{inside}/kept",
                "sensitive": True,
                "corpus_policy": {
                    "embedded": False,
                    "recallable": False,
                    "merge_eligible": False,
                },
            },
        },
    }
    (wiki.parent / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    _init_git_repo(wiki.parent)
    config = load_config(wiki.parent)
    store = facade_for(wiki.parent, config)
    _plan, plan_id = _shared_plan(wiki, subject_uids=["subjecta1", "subjectb1"])
    before = [subject_a.read_text(encoding="utf-8"), subject_b.read_text(encoding="utf-8")]

    outcome = write_apply(store, plan_id=plan_id, config=config, verdict=VERDICT_APPROVE)

    assert outcome.ok, (outcome.reason, outcome.issues)
    assert [i.code for i in outcome.post_write_issues] == ["shared-page-not-linked"]
    assert [subject_a.read_text(encoding="utf-8"), subject_b.read_text(encoding="utf-8")] == before
