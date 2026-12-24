# SPDX-License-Identifier: Apache-2.0
"""A queued name-collision merge must not drop field values (athenaeum#4152)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from athenaeum.decisions import list_pending_decisions
from athenaeum.models import parse_frontmatter, render_frontmatter
from athenaeum.name_collisions import resolve_name_collisions
from athenaeum.pending_merges import parse_pending_merges, resolve_merge
from tests.conftest import init_git_repo

_NAME = "Example Record"


def _store(wiki: Path) -> Any:
    from athenaeum.storage import facade_for

    return facade_for(wiki.parent)


def _page(wiki: Path, filename: str, body: str = "", **meta: Any) -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    full = {"uid": filename[:-3], "name": _NAME, "type": "company", **meta}
    path = wiki / filename
    path.write_text(render_frontmatter(full) + body, encoding="utf-8")
    return path


def _run(wiki: Path, **kwargs: Any) -> dict[str, int]:
    kwargs.setdefault("auto_merge", False)
    kwargs.setdefault("dry_run", False)
    return resolve_name_collisions(_store(wiki), **kwargs)


def _proposal(wiki: Path) -> Any:
    open_ = [p for p in parse_pending_merges(wiki / "_pending_merges.md") if not p.resolved]
    assert len(open_) == 1
    return open_[0]


def _draft_meta(wiki: Path) -> dict[str, Any]:
    # The queue stores a draft without its trailing line break (athenaeum#4151).
    return parse_frontmatter(_proposal(wiki).draft_merged_body + "\n")[0]


def _split_record(wiki: Path, body: str = "") -> tuple[Path, Path]:
    one = _page(
        wiki,
        "aaa-example.md",
        body,
        a="alpha",
        domains=["one.example"],
        source="manual:first",
    )
    two = _page(
        wiki,
        "bbb-example.md",
        b="beta",
        domains=["one.example", "two.example"],
        source="manual:second",
    )
    return one, two


def test_draft_is_union_with_per_value_sources(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _split_record(wiki)
    _run(wiki)

    meta = _draft_meta(wiki)
    assert meta["a"] == "alpha"
    assert meta["b"] == "beta"
    assert meta["domains"] == ["one.example", "two.example"]
    assert meta["uid"] == "aaa-example"
    assert meta["field_sources"]["b"] == "manual:second"
    assert {"value": "two.example", "source": "manual:second"} in meta["field_sources"]["domains"]
    assert {"value": "one.example", "source": "manual:first"} in meta["field_sources"]["domains"]
    assert "Approving would drop" not in _proposal(wiki).rationale


def test_approving_the_union_keeps_every_value_on_the_live_page(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    one, _two = _split_record(wiki, "Body text.\n")
    init_git_repo(tmp_path)
    _run(wiki)

    result = resolve_merge(
        wiki / "_pending_merges.md", _proposal(wiki).id, "approve", store=_store(wiki)
    )

    assert result["ok"], result
    meta = parse_frontmatter(one.read_text(encoding="utf-8"))[0]
    assert (meta["uid"], meta["a"], meta["b"]) == ("aaa-example", "alpha", "beta")
    assert meta["domains"] == ["one.example", "two.example"]
    assert meta["field_sources"]["b"] == "manual:second"


def test_conflicting_scalar_keeps_canonical_and_is_named(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", industry="Widgets")
    _page(wiki, "bbb-example.md", industry="Gadgets")
    _run(wiki)

    assert _draft_meta(wiki)["industry"] == "Widgets"
    proposal = _proposal(wiki)
    assert "Conflicting fields" in proposal.rationale
    assert "industry" in proposal.rationale
    assert 'Approving would drop values of: ["industry"]' in proposal.rationale

    item = list_pending_decisions(_store(wiki))[0]
    approve = next(o for o in item["presentation"]["options"] if o["value"] == "approve")
    assert "industry" in " ".join(approve["cons"])
    accept = next(
        o for o in item["presentation"]["options"] if o["value"] == "approve-drop-values"
    )
    assert "industry" in " ".join(accept["cons"])
    assert "approve-drop-values" in item["response_schema"]["properties"]["verdict"]["enum"]
    assert "industry" in item["presentation"]["context"]


def test_two_non_canonical_pages_that_disagree_are_named(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md")
    _page(wiki, "bbb-example.md", industry="Widgets")
    _page(wiki, "ccc-example.md", industry="Gadgets")
    _run(wiki)

    assert _draft_meta(wiki)["industry"] == "Widgets"
    assert "industry" in _proposal(wiki).rationale


def test_restricted_page_values_are_not_copied_but_are_named(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", a="alpha")
    _page(wiki, "bbb-example.md", b="beta", access="confidential")
    _run(wiki)

    meta = _draft_meta(wiki)
    assert "b" not in meta
    assert "access" not in meta
    assert '"b"' in _proposal(wiki).rationale


def test_folded_source_aliases_are_kept(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", aliases=["First Alias"])
    _page(wiki, "bbb-example.md", aliases=["Second Alias"])
    _run(wiki)

    assert _draft_meta(wiki)["aliases"] == ["First Alias", "Second Alias"]


def test_unambiguous_collision_drafts_the_canonical_page_verbatim(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    one = _page(wiki, "aaa-example.md", "Body text.\n", a="alpha")
    _page(wiki, "bbb-example.md", a="alpha")
    _run(wiki)

    assert _proposal(wiki).draft_merged_body == one.read_text(encoding="utf-8").strip("\n")
    assert "Approving would drop" not in _proposal(wiki).rationale


def test_queued_canonical_only_draft_is_refreshed_in_place(tmp_path: Path) -> None:
    from athenaeum.pending_merges import NAME_COLLISION_RATIONALE_PREFIX, write_pending_merge

    wiki = tmp_path / "wiki"
    one, two = _split_record(wiki)
    merges = wiki / "_pending_merges.md"
    write_pending_merge(
        merges,
        merge_target_name=one.stem,
        sources=[str(one), str(two)],
        rationale=f"{NAME_COLLISION_RATIONALE_PREFIX}: queued before the union draft.",
        draft_merged_body=one.read_text(encoding="utf-8"),
        confidence=0.0,
        created_at="2026-01-02",
    )
    before = _proposal(wiki)

    _run(wiki)

    after = _proposal(wiki)
    assert after.id == before.id
    assert after.created_at == "2026-01-02"
    assert _draft_meta(wiki)["b"] == "beta"
    assert not (wiki / "_pending_merges_archive.md").exists()


def test_comparator_auto_apply_refuses_a_draft_that_drops_values(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from athenaeum import name_collisions

    monkeypatch.setattr(
        name_collisions, "_content_comparator_confidence", lambda *a, **k: (1.0, [])
    )
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", industry="Widgets")
    two = _page(wiki, "bbb-example.md", industry="Gadgets")
    init_git_repo(tmp_path)

    counts = _run(
        wiki, config={"librarian": {"reversible_verdict_auto_apply_enabled": True}}
    )

    assert counts["merged"] == 0
    assert "Gadgets" in two.read_text(encoding="utf-8")
    assert "status: folded" not in two.read_text(encoding="utf-8")


def test_deterministic_auto_merge_refuses_a_draft_that_drops_values(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    _page(wiki, "aaa-example.md", "Body text.\n", access="confidential")
    two = _page(wiki, "bbb-example.md", aliases=["Second Alias"])
    init_git_repo(tmp_path)

    assert _run(wiki, auto_merge=True, dry_run=True)["unambiguous"] == 0
    counts = _run(wiki, auto_merge=True)

    assert (counts["unambiguous"], counts["merged"]) == (0, 0)
    assert "status: folded" not in two.read_text(encoding="utf-8")
