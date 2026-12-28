# SPDX-License-Identifier: Apache-2.0
"""Tests for ``athenaeum decisions propose-fold`` (issue athenaeum#747).

Before this command, consolidating duplicate entities required hand-building a
``_pending_merges.md`` block through the Python API — exactly how the athenaeum#748
``write_kind`` misclassification got introduced. ``propose-fold`` makes an
operator-decided fold expressible from the CLI, deriving every field the fold
mechanics depend on (target name from the canonical page's ``name:``, write_kind
from the corpus) so no hand construction is needed.

The command shipped as ``athenaeum merges propose-fold``; issue
athenaeum#2456 moved it under ``athenaeum decisions`` and issue
athenaeum#2457 removed the ``merges`` noun, so ``decisions`` is now the
only spelling.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

from athenaeum.cli import main as cli_main
from athenaeum.merge_resolution import resolve_merge
from athenaeum.models import is_tombstone, parse_frontmatter, tombstone_target
from athenaeum.pending_merges import parse_pending_merges
from athenaeum.storage import StorageFacade, facade_for
from tests.conftest import init_git_repo


def _wiki_store(wiki: Path) -> StorageFacade:
    """The store of the knowledge root that holds *wiki* (athenaeum#3919)."""
    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


def _wiki_page(path: Path, *, name: str, body: str) -> None:
    path.write_text(
        "---\n" f"name: {name}\n" "type: concept\n" "---\n" + body, encoding="utf-8"
    )


def _run(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(argv)
    return rc, buf.getvalue()


def _seed(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """A canonical page (filename == its name slug) + two source duplicates."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "maria-springer.md"
    _wiki_page(canonical, name="Maria Springer", body="RICH canonical body\n")
    src_b = wiki / "springer-maria.md"
    src_c = wiki / "m-springer.md"
    _wiki_page(src_b, name="Springer Maria", body="thin dup b\n")
    _wiki_page(src_c, name="M Springer", body="thin dup c\n")
    return wiki, canonical, src_b, src_c


# ---------------------------------------------------------------------------
# AC 1 / 2 — queues one proposal; sources [A, B, C]; target name = A's name;
# write_kind derived, not an argument.
# ---------------------------------------------------------------------------


def test_apply_queues_one_proposal_with_expected_sources_and_target(
    tmp_path: Path,
) -> None:
    wiki, canonical, src_b, src_c = _seed(tmp_path)
    rc, _out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--into",
            "maria-springer",
            "--source",
            "springer-maria",
            "--source",
            "m-springer",
            "--apply",
        ]
    )
    assert rc == 0
    pms = parse_pending_merges(wiki / "_pending_merges.md")
    assert len(pms) == 1
    pm = pms[0]
    # target name derived from the canonical page's `name:` frontmatter.
    assert pm.merge_target_name == "Maria Springer"
    # sources are [A, B, C] with A = --into (resolved absolute paths).
    assert pm.sources == [str(canonical), str(src_b), str(src_c)]
    # write_kind derived, not taken from a caller argument.
    assert pm.write_kind == "fold-into-existing"


def test_no_write_kind_argument_exists(tmp_path: Path) -> None:
    """write_kind is derived — there is no flag to set it (AC: not an argument)."""
    import pytest

    _seed(tmp_path)
    # argparse rejects the unknown flag: it calls sys.exit(2) -> SystemExit.
    with pytest.raises(SystemExit) as exc:
        cli_main(
            [
                "decisions",
                "propose-fold",
                "--path",
                str(tmp_path),
                "--into",
                "maria-springer",
                "--source",
                "springer-maria",
                "--write-kind",
                "create-merged",
            ]
        )
    assert exc.value.code == 2


# ---------------------------------------------------------------------------
# AC — default draft is the canonical page's current text; --draft-file
# overrides; the fold does not rewrite the canonical body.
# ---------------------------------------------------------------------------


def _op(tmp_path: Path) -> Path:
    """Operator-named draft files live beside the knowledge root, not inside it.

    The command opens a store on the knowledge root, and an operator-named file may
    not live inside a store location (athenaeum#3486).
    """
    op = tmp_path.with_name(tmp_path.name + "-operator")
    op.mkdir(exist_ok=True)
    return op


def test_default_draft_is_canonical_current_text(tmp_path: Path) -> None:
    wiki, canonical, _src_b, _src_c = _seed(tmp_path)
    canonical_text = canonical.read_text(encoding="utf-8")
    # The canonical body differs from every source (per the AC's fixture).
    rc, _out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--into",
            "maria-springer",
            "--source",
            "springer-maria",
            "--apply",
        ]
    )
    assert rc == 0
    pm = parse_pending_merges(wiki / "_pending_merges.md")[0]
    # The proposed draft is the canonical page's current text verbatim (the
    # render fence strips a single trailing newline in storage — the only
    # transformation, and one the pre-existing block format already applies).
    assert pm.draft_merged_body == canonical_text.rstrip("\n")


def test_draft_file_overrides(tmp_path: Path) -> None:
    """A body-only ``--draft-file`` overrides the body and KEEPS the canonical's
    frontmatter (issue athenaeum#2125). Before that fix this stored the file
    verbatim, so approving wiped `uid`/`type`/`access`/`tags` off the page."""
    wiki, canonical, _src_b, _src_c = _seed(tmp_path)
    canonical_frontmatter = "---\nname: Maria Springer\ntype: concept\n---\n"
    assert canonical.read_text(encoding="utf-8").startswith(canonical_frontmatter)
    draft = _op(tmp_path) / "merged.md"
    draft.write_text("genuinely content-merged body\n", encoding="utf-8")
    rc, _out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--into",
            "maria-springer",
            "--source",
            "springer-maria",
            "--draft-file",
            str(draft),
            "--apply",
        ]
    )
    assert rc == 0
    pm = parse_pending_merges(wiki / "_pending_merges.md")[0]
    assert pm.draft_merged_body == (
        canonical_frontmatter + "genuinely content-merged body"
    )


# ---------------------------------------------------------------------------
# Issue athenaeum#2125 — `--draft-file` is whole PAGE text, so the two shapes
# are explicit: a body-only file inherits the canonical's frontmatter, and a
# full-page file must keep the canonical's `uid:`.
# ---------------------------------------------------------------------------


def _frontmatter_keys_wiki(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A canonical page carrying the full key set the live folds lost, plus one
    unambiguously foldable source (no shared slug, so approve writes the
    canonical rather than hitting the athenaeum#2118 collision path)."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "orca.md"
    canonical.write_text(
        "---\n"
        "uid: 63c79893\n"
        "type: concept\n"
        "name: ORCA\n"
        "access: public\n"
        "tags:\n"
        "  - program\n"
        "description: The ORCA program.\n"
        "---\n"
        "CANON body\n",
        encoding="utf-8",
    )
    src = wiki / "11f97c0c-orca-program.md"
    _uid_wiki_page(src, uid="11f97c0c", name="ORCA Program", body="A body\n")
    return wiki, canonical, src


#: ``--into``/``--source`` for :func:`_frontmatter_keys_wiki`.
_FM_KEYS_ARGS = ("--into", "orca", "--source", "11f97c0c-orca-program.md")


def test_body_only_draft_inherits_frontmatter_and_survives_approve(
    tmp_path: Path,
) -> None:
    """AC1: a frontmatter-less draft queues with the canonical's frontmatter
    prepended, and approving keeps every identity key while gaining aliases."""
    wiki, canonical, src = _frontmatter_keys_wiki(tmp_path)
    before_meta, _ = parse_frontmatter(canonical.read_text(encoding="utf-8"))
    draft = _op(tmp_path) / "body.md"
    draft.write_text("# ORCA\n\nMERGED body only\n", encoding="utf-8")
    init_git_repo(wiki)

    rc, plan = _propose(
        tmp_path,
        *_FM_KEYS_ARGS,
        "--draft-file",
        str(draft),
        "--apply",
    )
    assert rc == 0, plan

    merges_path = wiki / "_pending_merges.md"
    queued = parse_pending_merges(merges_path)[0]
    # The queued draft is PAGE text: the canonical's frontmatter verbatim,
    # then the file's body.
    assert queued.draft_merged_body.startswith(
        "---\nuid: 63c79893\ntype: concept\nname: ORCA\n"
    )
    queued_meta, queued_body = parse_frontmatter(queued.draft_merged_body)
    assert queued_body.strip() == "# ORCA\n\nMERGED body only".strip()
    for key in ("uid", "type", "name", "access", "tags", "description"):
        assert queued_meta[key] == before_meta[key], key

    result = resolve_merge(merges_path, queued.id, "approve", store=_wiki_store(wiki))
    assert result["ok"] is True, result
    after_meta, after_body = parse_frontmatter(canonical.read_text(encoding="utf-8"))
    for key in ("uid", "type", "name", "access", "tags", "description"):
        assert after_meta[key] == before_meta[key], key
    assert "MERGED body only" in after_body
    # ...and the fold still did its own job: the source is a tombstone and its
    # name is recorded as an alias on the canonical.
    assert is_tombstone(parse_frontmatter(src.read_text(encoding="utf-8"))[0])
    assert after_meta.get("aliases")


def test_full_page_draft_with_mismatched_uid_is_refused(tmp_path: Path) -> None:
    """AC2: a draft whose frontmatter `uid` is not the canonical's is refused
    with rc 2, naming both uids, and nothing is written."""
    wiki, _canonical, _src = _frontmatter_keys_wiki(tmp_path)
    draft = _op(tmp_path) / "draft.md"
    draft.write_text(
        "---\nuid: deadbeef\nname: ORCA\ntype: concept\n---\nMERGED\n",
        encoding="utf-8",
    )
    rc, payload = _propose(
        tmp_path,
        *_FM_KEYS_ARGS,
        "--draft-file",
        str(draft),
        "--apply",
    )
    assert rc == 2
    assert payload["ok"] is False
    assert "deadbeef" in payload["error"]  # the draft's uid
    assert "63c79893" in payload["error"]  # the canonical's uid
    assert not (wiki / "_pending_merges.md").exists()


def test_full_page_draft_without_uid_is_refused_against_uid_canonical(
    tmp_path: Path,
) -> None:
    """AC2, the absent-vs-present case: a frontmatter block that simply omits
    `uid:` differs from the canonical's uid just as much as a wrong one."""
    wiki, _canonical, _src = _frontmatter_keys_wiki(tmp_path)
    draft = _op(tmp_path) / "draft.md"
    draft.write_text("---\nname: ORCA\ntype: concept\n---\nMERGED\n", encoding="utf-8")
    rc, payload = _propose(
        tmp_path,
        *_FM_KEYS_ARGS,
        "--draft-file",
        str(draft),
        "--apply",
    )
    assert rc == 2
    assert "(none)" in payload["error"]
    assert "63c79893" in payload["error"]
    assert not (wiki / "_pending_merges.md").exists()


def test_dry_run_reports_draft_source_shape_in_text_and_json(tmp_path: Path) -> None:
    """AC4: both dry-run renderings name which shape the draft file is."""
    wiki, _canonical, _src = _frontmatter_keys_wiki(tmp_path)
    body_only = _op(tmp_path) / "body.md"
    body_only.write_text("MERGED body only\n", encoding="utf-8")
    full_page = _op(tmp_path) / "page.md"
    full_page.write_text(
        "---\nuid: 63c79893\nname: ORCA\ntype: concept\n---\nMERGED\n",
        encoding="utf-8",
    )
    args = _FM_KEYS_ARGS

    _, plan = _propose(tmp_path, *args, "--draft-file", str(body_only))
    assert plan["draft_source"].endswith("body-only (canonical frontmatter inherited)")
    assert str(body_only) in plan["draft_source"]

    _, plan = _propose(tmp_path, *args, "--draft-file", str(full_page))
    assert plan["draft_source"].endswith("full page")
    assert str(full_page) in plan["draft_source"]

    rc, out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            *args,
            "--draft-file",
            str(body_only),
        ]
    )
    assert rc == 0
    assert "body-only (canonical frontmatter inherited)" in out

    rc, out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            *args,
            "--draft-file",
            str(full_page),
        ]
    )
    assert rc == 0
    assert "full page" in out
    assert not (wiki / "_pending_merges.md").exists()


def test_frontmatterless_canonical_is_refused_before_any_draft_handling(
    tmp_path: Path,
) -> None:
    """Why the body-only path can assume there IS frontmatter to inherit: a
    canonical with no loadable frontmatter block has no `name:` either, so it
    is refused before the draft is read at all."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "orca.md").write_text("no frontmatter at all\n", encoding="utf-8")
    _wiki_page(wiki / "dup.md", name="Dup", body="d\n")
    draft = _op(tmp_path) / "body.md"
    draft.write_text("MERGED body only\n", encoding="utf-8")
    rc, payload = _propose(
        tmp_path, "--into", "orca", "--source", "dup", "--draft-file", str(draft)
    )
    assert rc == 2
    assert "name:" in payload["error"]


# ---------------------------------------------------------------------------
# AC — dry-run writes nothing and prints canonical, sources, write_kind.
# ---------------------------------------------------------------------------


def test_dry_run_writes_nothing_and_prints_plan(tmp_path: Path) -> None:
    wiki, _canonical, _src_b, _src_c = _seed(tmp_path)
    rc, out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--into",
            "maria-springer",
            "--source",
            "springer-maria",
            "--source",
            "m-springer",
        ]
    )
    assert rc == 0
    # Nothing queued.
    assert not (wiki / "_pending_merges.md").exists()
    # The plan names the canonical page, each source, and the derived write_kind.
    assert "maria-springer" in out
    assert "springer-maria" in out
    assert "m-springer" in out
    assert "fold-into-existing" in out


def test_dry_run_json_plan(tmp_path: Path) -> None:
    wiki, canonical, src_b, _src_c = _seed(tmp_path)
    rc, out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--json",
            "--into",
            "maria-springer",
            "--source",
            "springer-maria",
        ]
    )
    assert rc == 0
    plan = json.loads(out)
    assert plan["ok"] is True
    assert plan["applied"] is False
    assert plan["merge_target_name"] == "Maria Springer"
    assert plan["write_kind"] == "fold-into-existing"
    assert plan["sources"] == [str(canonical), str(src_b)]
    assert not (wiki / "_pending_merges.md").exists()


# ---------------------------------------------------------------------------
# AC — refusals: --into not an existing page; --source equals --into; a
# canonical page whose filename is not its slug.
# ---------------------------------------------------------------------------


def test_refuses_nonexistent_into(tmp_path: Path) -> None:
    _seed(tmp_path)
    rc, _out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--into",
            "does-not-exist",
            "--source",
            "springer-maria",
        ]
    )
    assert rc == 2


def test_refuses_source_equals_into(tmp_path: Path) -> None:
    _seed(tmp_path)
    rc, _out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--into",
            "maria-springer",
            "--source",
            "maria-springer",
        ]
    )
    assert rc == 2


def test_refuses_rejected_pair(tmp_path: Path) -> None:
    """athenaeum#2546 ("honoured everywhere" — propose-fold's own refusal):
    --into and a --source linked by merge_rejected_with must be refused
    before anything is queued, on --apply as well as dry-run.
    """
    wiki, canonical, src_b, src_c = _seed(tmp_path)
    # src_b previously rejected merging with the canonical.
    src_b.write_text(
        "---\nname: Springer Maria\ntype: concept\n"
        'merge_rejected_with: ["Maria Springer"]\n'
        "---\nthin dup b\n",
        encoding="utf-8",
    )

    rc, out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--json",
            "--into",
            "maria-springer",
            "--source",
            "springer-maria",
        ]
    )
    assert rc == 2
    assert "merge_rejected_with" in out

    # --apply refuses identically — nothing queued.
    rc_apply, out_apply = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--json",
            "--into",
            "maria-springer",
            "--source",
            "springer-maria",
            "--apply",
        ]
    )
    assert rc_apply == 2
    assert "merge_rejected_with" in out_apply
    assert not (wiki / "_pending_merges.md").exists()


def test_rejected_pair_proposable_again_once_cooldown_lapses(tmp_path: Path) -> None:
    """athenaeum#2546 review finding (Seer, PR athenaeum#2638): propose-fold's
    own refusal must be cooldown-aware, same as the nightly wiki-dedupe
    clusterer -- otherwise an operator-driven propose-fold is STRICTER than
    the automatic path for the identical pair once
    `librarian.rejected_merge_cooldown_days` lapses. Uses a REAL
    `athenaeum.yaml` (the CLI always resolves config from the knowledge
    root on disk), not an in-memory config dict.
    """
    from datetime import datetime, timedelta, timezone

    from athenaeum.merge_resolution import resolve_merge
    from athenaeum.pending_merges import (
        ingest_resolved_merges,
        parse_pending_merges,
        write_pending_merge,
    )

    wiki, canonical, src_b, _src_c = _seed(tmp_path)
    merges_path = wiki / "_pending_merges.md"
    write_pending_merge(
        merges_path,
        merge_target_name="Maria Springer",
        sources=[str(canonical), str(src_b)],
        rationale="fixture rejection",
        draft_merged_body="draft",
        confidence=0.9, store=_wiki_store(merges_path.parent),
    )
    pm_id = parse_pending_merges(merges_path)[0].id
    old = (datetime.now(timezone.utc) - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = resolve_merge(merges_path, pm_id, "reject", store=_wiki_store(wiki), answered_at=old)
    assert result["ok"] is True
    ingest_resolved_merges(merges_path, store=_wiki_store(merges_path.parent))

    (tmp_path / "athenaeum.yaml").write_text(
        "librarian:\n  rejected_merge_cooldown_days: 30\n", encoding="utf-8"
    )

    # Refused while cooldown is in force is covered by test_refuses_rejected_pair
    # (cooldown_days=0 / unset there). Here the SAME shape of rejection, now
    # 31 days old against a 30-day cooldown, must be let through.
    rc, out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--json",
            "--into",
            "maria-springer",
            "--source",
            "springer-maria",
        ]
    )
    assert rc == 0, out
    assert json.loads(out)["ok"] is True


def test_refuses_canonical_whose_filename_is_not_its_slug(tmp_path: Path) -> None:
    """A page whose filename matches neither the bare-slug form nor its OWN
    `<uid>-<slug>.md` form (no `uid:` frontmatter here at all, so the
    uid-prefixed identity form can never match) would classify as
    create-merged (not fold) — refuse at proposal time rather than queue a
    proposal that silently would not delete the sources (athenaeum#748)."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    # filename stem "4c7946d3-maria-springer" != slugify("Maria Springer"),
    # and there is no `uid: 4c7946d3` frontmatter to validate it by identity.
    uid_page = wiki / "4c7946d3-maria-springer.md"
    _wiki_page(uid_page, name="Maria Springer", body="body\n")
    src = wiki / "dup.md"
    _wiki_page(src, name="Dup", body="d\n")
    rc, out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--json",
            "--into",
            "4c7946d3-maria-springer",
            "--source",
            "dup",
        ]
    )
    assert rc == 2
    payload = json.loads(out)
    assert payload["ok"] is False
    assert "slugifies" in payload["error"]
    # issue athenaeum#1635: the refusal must no longer recommend a renamer that
    # cannot act on this page (it only feeds the name-is-an-email path).
    assert "migrate-pii" not in payload["error"]
    assert not (wiki / "_pending_merges.md").exists()


# ---------------------------------------------------------------------------
# issue athenaeum#1635 — identity-based resolution: a `<uid>-<slug>.md` canonical
# page (the real corpus convention) is accepted when uid:/name: match the
# filename; two live pages resolving to the same slug stay refused, naming
# both; the stale `migrate-pii --rename-only` recommendation is gone.
# ---------------------------------------------------------------------------


def _uid_wiki_page(path: Path, *, uid: str, name: str, body: str) -> None:
    path.write_text(
        "---\n" f"uid: {uid}\n" f"name: {name}\n" "type: concept\n" "---\n" + body,
        encoding="utf-8",
    )


def test_uid_prefixed_canonical_page_succeeds_in_dry_run(tmp_path: Path) -> None:
    """The corpus's real filename convention, `<uid>-<slug>.md`, is now an
    accepted canonical target when the page's own `uid:`/`name:` frontmatter
    matches the filename (issue athenaeum#1635)."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "f351b6a1-learn-something.md"
    _uid_wiki_page(canonical, uid="f351b6a1", name="Learn Something", body="RICH body\n")
    src = wiki / "dup.md"
    _wiki_page(src, name="Dup", body="d\n")
    rc, out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--json",
            "--into",
            "f351b6a1-learn-something",
            "--source",
            "dup",
        ]
    )
    assert rc == 0
    plan = json.loads(out)
    assert plan["ok"] is True
    assert plan["applied"] is False
    assert plan["merge_target_name"] == "Learn Something"
    assert plan["canonical_page"] == str(canonical)
    assert not (wiki / "_pending_merges.md").exists()


def test_refuses_ambiguous_target_naming_both_colliding_pages(tmp_path: Path) -> None:
    """Two live pages resolving to the same slug stay refused, and the error
    names both (issue athenaeum#1635 AC2) -- e.g. a bare-slug file and a
    uid-prefixed file that both carry the same `name:`."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    bare = wiki / "maria-springer.md"
    _wiki_page(bare, name="Maria Springer", body="bare body\n")
    uid_dup = wiki / "aaaa1111-maria-springer.md"
    _uid_wiki_page(uid_dup, uid="aaaa1111", name="Maria Springer", body="uid body\n")
    src = wiki / "dup.md"
    _wiki_page(src, name="Dup", body="d\n")
    rc, out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--json",
            "--into",
            "maria-springer",
            "--source",
            "dup",
        ]
    )
    assert rc == 2
    payload = json.loads(out)
    assert payload["ok"] is False
    assert "ambiguous" in payload["error"]
    assert "maria-springer.md" in payload["error"]
    assert "aaaa1111-maria-springer.md" in payload["error"]
    assert not (wiki / "_pending_merges.md").exists()


# ---------------------------------------------------------------------------
# AC — approval via the existing resolve_merge path is unchanged (no second
# write path): a queued proposal folds correctly and preserves the canonical
# body while deleting the sources.
# ---------------------------------------------------------------------------


def test_queued_proposal_folds_correctly_via_resolve_merge(tmp_path: Path) -> None:
    wiki, canonical, src_b, src_c = _seed(tmp_path)
    # Issue athenaeum#947: resolve_merge now refuses a fold-into-existing approve
    # outside a git repo — this is the one test in this module that actually
    # approves (the rest only exercise propose-fold's queueing/dry-run).
    init_git_repo(wiki)
    rc, _out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--into",
            "maria-springer",
            "--source",
            "springer-maria",
            "--source",
            "m-springer",
            "--apply",
        ]
    )
    assert rc == 0
    merges_path = wiki / "_pending_merges.md"
    pm_id = parse_pending_merges(merges_path)[0].id

    result = resolve_merge(merges_path, pm_id, "approve", store=_wiki_store(wiki))

    assert result["ok"] is True
    # Canonical page survived; the two source duplicates were folded away --
    # tombstoned in place, not deleted (issue athenaeum#716).
    assert canonical.exists()
    assert src_b.exists()
    assert src_c.exists()
    for src in (src_b, src_c):
        src_meta, _ = parse_frontmatter(src.read_text(encoding="utf-8"))
        assert is_tombstone(src_meta)
        assert tombstone_target(src_meta) == "maria-springer"
    assert set(result["folded_sources"]) == {str(src_b), str(src_c)}
    # The canonical body prose is preserved (a fold does not rewrite it).
    assert "RICH canonical body" in canonical.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Issue athenaeum#1642 — the APPROVE-time half. athenaeum#1635 taught
# propose-fold to accept a `<uid>-<slug>.md` canonical page, but
# ``classify_write_kind`` / ``resolve_merge`` still resolved the target by
# filename shape, so the proposal queued and then did not fold.
# ---------------------------------------------------------------------------


def test_queued_uid_prefixed_fold_actually_folds_on_approve(tmp_path: Path) -> None:
    """End-to-end reproduction: propose-fold --apply into a `<uid>-<slug>.md`
    canonical page, then approve. The proposal must derive
    ``write_kind="fold-into-existing"`` and the approve must FOLD the source
    pages into the existing canonical file (tombstoning them, issue athenaeum#716)
    -- not create a second page beside it and leave every source untouched."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "f351b6a1-learn-s-i-m-p-l-e.md"
    _uid_wiki_page(
        canonical,
        uid="f351b6a1",
        name="Learn S.I.M.P.L.E.",
        body="RICH canonical body\n",
    )
    src_b = wiki / "learn-simple.md"
    src_c = wiki / "simple-method.md"
    _wiki_page(src_b, name="Learn Simple", body="thin dup b\n")
    _wiki_page(src_c, name="Simple Method", body="thin dup c\n")
    init_git_repo(wiki)

    rc, _out = _run(
        [
            "decisions",
            "propose-fold",
            "--path",
            str(tmp_path),
            "--into",
            "f351b6a1-learn-s-i-m-p-l-e",
            "--source",
            "learn-simple",
            "--source",
            "simple-method",
            "--apply",
        ]
    )
    assert rc == 0
    merges_path = wiki / "_pending_merges.md"
    queued = parse_pending_merges(merges_path)[0]
    # The classification itself -- create-merged here was the bug.
    assert queued.write_kind == "fold-into-existing"

    result = resolve_merge(merges_path, queued.id, "approve", store=_wiki_store(wiki))

    assert result["ok"] is True
    # Folded INTO the existing uid-prefixed page: sources tombstoned (never
    # deleted, issue athenaeum#716), canonical kept.
    assert canonical.exists()
    assert src_b.exists()
    assert src_c.exists()
    for src in (src_b, src_c):
        src_meta, _ = parse_frontmatter(src.read_text(encoding="utf-8"))
        assert is_tombstone(src_meta)
        # Issue athenaeum#2545: folded_into carries the canonical's resolved
        # FILENAME stem -- the bare target_slug (slugify of the canonical's
        # human-readable name) names no file for this uid-prefixed
        # canonical, which is exactly the dangling-redirect bug that issue
        # fixed.
        assert tombstone_target(src_meta) == "f351b6a1-learn-s-i-m-p-l-e"
    assert set(result["folded_sources"]) == {str(src_b), str(src_c)}
    # No 29th page beside it -- the bare-slug file must never be created.
    assert not (wiki / "learn-s-i-m-p-l-e.md").exists()
    # Aliases pick up the folded-away slugs, and NOT the canonical's own stem
    # (which is what the slug-only exclusion used to let through).
    assert set(result["aliases_added"]) == {"learn-simple", "simple-method"}
    assert "f351b6a1-learn-s-i-m-p-l-e" not in set(result["aliases_added"])


# ---------------------------------------------------------------------------
# Issue athenaeum#2082 — tombstone siblings, uid references, renamed canonical.
# ---------------------------------------------------------------------------


def _tombstone_page(path: Path, *, uid: str, name: str, into: str) -> None:
    path.write_text(
        "---\n"
        f"uid: {uid}\n"
        f"name: {name}\n"
        "type: concept\n"
        "status: folded\n"
        f"folded_into: {into}\n"
        "---\nredirect\n",
        encoding="utf-8",
    )


def _propose(tmp_path: Path, *argv: str) -> tuple[int, dict]:
    rc, out = _run(["decisions", "propose-fold", "--path", str(tmp_path), "--json", *argv])
    return rc, json.loads(out)


def test_tombstone_siblings_do_not_make_target_ambiguous(tmp_path: Path) -> None:
    """AC1: pages sharing the slug only as `status: folded` tombstones neither
    collide with the live canonical nor block it; approve folds into it."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "d330fd98-csv-exception.md"
    _uid_wiki_page(canonical, uid="d330fd98", name="CSV Exception", body="LIVE body\n")
    # Tombstones sort both before and after the live page.
    _tombstone_page(
        wiki / "05d6bfad-csv-exception.md", uid="05d6bfad", name="CSV Exception", into="x"
    )
    _tombstone_page(
        wiki / "e94cfb6c-csv-exception.md", uid="e94cfb6c", name="CSV Exception", into="x"
    )
    src = wiki / "dup.md"
    _wiki_page(src, name="Dup", body="d\n")
    init_git_repo(wiki)

    rc, plan = _propose(
        tmp_path, "--into", "d330fd98-csv-exception.md", "--source", "dup", "--apply"
    )
    assert rc == 0, plan
    assert plan["canonical_page"] == str(canonical)
    assert plan["write_kind"] == "fold-into-existing"

    merges_path = wiki / "_pending_merges.md"
    queued = parse_pending_merges(merges_path)[0]
    result = resolve_merge(merges_path, queued.id, "approve", store=_wiki_store(wiki))
    assert result["ok"] is True, result
    assert is_tombstone(parse_frontmatter(src.read_text(encoding="utf-8"))[0])
    assert "LIVE body" in canonical.read_text(encoding="utf-8")


def test_two_live_pages_keyed_on_stem_beside_tombstones(tmp_path: Path) -> None:
    # Issue athenaeum#2118: an exact `<uid>-<slug>.md` canonical with a live
    # same-slug page is no longer refused; it is keyed on its filename stem.
    # The tombstone sibling is still never named as a collision.
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    _uid_wiki_page(wiki / "aaaa1111-csv.md", uid="aaaa1111", name="CSV", body="a\n")
    _uid_wiki_page(wiki / "bbbb2222-csv.md", uid="bbbb2222", name="CSV", body="b\n")
    _tombstone_page(wiki / "cccc3333-csv.md", uid="cccc3333", name="CSV", into="x")
    _wiki_page(wiki / "dup.md", name="Dup", body="d\n")
    rc, payload = _propose(tmp_path, "--into", "aaaa1111-csv", "--source", "dup")
    assert rc == 0, payload
    assert payload["merge_target_name"] == "aaaa1111-csv"
    assert any("bbbb2222-csv.md" in n for n in payload["notes"])
    assert "cccc3333" not in " ".join(payload["notes"])


def test_bare_uid_resolves_the_one_live_page(tmp_path: Path) -> None:
    """AC1: `--into <uid>` / `--source <uid>` name the single live page."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "d330fd98-csv-exception.md"
    _uid_wiki_page(canonical, uid="d330fd98", name="CSV Exception", body="LIVE\n")
    _tombstone_page(
        wiki / "05d6bfad-csv-exception.md", uid="05d6bfad", name="CSV Exception", into="x"
    )
    other = wiki / "9f9f9f9f-other-thing.md"
    _uid_wiki_page(other, uid="9f9f9f9f", name="Other Thing", body="o\n")
    rc, plan = _propose(tmp_path, "--into", "d330fd98", "--source", "9f9f9f9f")
    assert rc == 0, plan
    assert plan["canonical_page"] == str(canonical)
    assert plan["folded_sources"] == [str(other.resolve())]


def test_bare_uid_naming_only_a_tombstone_is_refused(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    _uid_wiki_page(wiki / "d330fd98-csv.md", uid="d330fd98", name="CSV", body="L\n")
    _tombstone_page(wiki / "05d6bfad-csv.md", uid="05d6bfad", name="CSV", into="x")
    rc, payload = _propose(tmp_path, "--into", "d330fd98", "--source", "05d6bfad")
    assert rc == 2
    assert "not an existing wiki page" in payload["error"]
    # An explicit path to a tombstone is refused as a tombstone.
    rc, payload = _propose(tmp_path, "--into", "d330fd98", "--source", "05d6bfad-csv.md")
    assert rc == 2
    assert "tombstone" in payload["error"]


def test_renamed_canonical_accepted_by_uid_and_records_drift(tmp_path: Path) -> None:
    """AC2: `81461ddb-alissa.md` with `name: Alissa Hsu Lynch` is accepted
    (filename prefix == own uid); drift is noted; approve folds into THAT
    page rather than creating a duplicate."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "81461ddb-alissa.md"
    _uid_wiki_page(canonical, uid="81461ddb", name="Alissa Hsu Lynch", body="RICH\n")
    src = wiki / "alissa-lynch.md"
    _wiki_page(src, name="Alissa Lynch", body="thin\n")
    init_git_repo(wiki)

    rc, plan = _propose(
        tmp_path, "--into", "81461ddb-alissa.md", "--source", "alissa-lynch", "--apply"
    )
    assert rc == 0, plan
    assert plan["write_kind"] == "fold-into-existing"
    assert len(plan["notes"]) == 1
    assert "drift" in plan["notes"][0]
    assert "Alissa Hsu Lynch" in plan["notes"][0]

    merges_path = wiki / "_pending_merges.md"
    queued = parse_pending_merges(merges_path)[0]
    assert "drift" in queued.rationale
    result = resolve_merge(merges_path, queued.id, "approve", store=_wiki_store(wiki))
    assert result["ok"] is True, result
    assert is_tombstone(parse_frontmatter(src.read_text(encoding="utf-8"))[0])
    assert not (wiki / "alissa.md").exists()
    assert "RICH" in canonical.read_text(encoding="utf-8")


def test_renamed_canonical_with_foreign_uid_prefix_still_refused(tmp_path: Path) -> None:
    """AC2 guard: the filename prefix must be the page's OWN uid."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    _uid_wiki_page(wiki / "deadbeef-alissa.md", uid="81461ddb", name="Alissa Hsu Lynch", body="b\n")
    _wiki_page(wiki / "dup.md", name="Dup", body="d\n")
    rc, payload = _propose(tmp_path, "--into", "deadbeef-alissa", "--source", "dup")
    assert rc == 2
    assert "slugifies" in payload["error"]


def test_bare_slug_tombstone_beside_live_uid_canonical_folds_on_approve(
    tmp_path: Path,
) -> None:
    """Review finding on athenaeum#2082: a bare-slug tombstone must not be picked as the
    approve-time target (fold_target_is_tombstone would wedge the proposal)."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    bare_tomb = wiki / "csv-exception.md"
    _tombstone_page(bare_tomb, uid="05d6bfad", name="CSV Exception", into="x")
    canonical = wiki / "d330fd98-csv-exception.md"
    _uid_wiki_page(canonical, uid="d330fd98", name="CSV Exception", body="LIVE body\n")
    src = wiki / "dup.md"
    _wiki_page(src, name="Dup", body="d\n")
    init_git_repo(wiki)

    rc, plan = _propose(
        tmp_path, "--into", "d330fd98-csv-exception.md", "--source", "dup", "--apply"
    )
    assert rc == 0, plan
    merges_path = wiki / "_pending_merges.md"
    queued = parse_pending_merges(merges_path)[0]
    assert queued.write_kind == "fold-into-existing"
    result = resolve_merge(merges_path, queued.id, "approve", store=_wiki_store(wiki))
    assert result["ok"] is True, result
    assert is_tombstone(parse_frontmatter(src.read_text(encoding="utf-8"))[0])
    assert "LIVE body" in canonical.read_text(encoding="utf-8")
    assert "redirect" in bare_tomb.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Issue athenaeum#2118 — sources never make their own target ambiguous, and a
# `<uid>-<slug>.md` canonical with live same-slug pages is keyed on its
# filename stem (as the nightly name-collision path does).
# ---------------------------------------------------------------------------


def _orca_wiki(tmp_path: Path, *, with_third: bool) -> tuple[Path, Path, Path, Path, Path | None]:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "63c79893-orca.md"
    _uid_wiki_page(canonical, uid="63c79893", name="ORCA", body="CANON body\n")
    src_a = wiki / "11f97c0c-orca.md"
    _uid_wiki_page(src_a, uid="11f97c0c", name="ORCA", body="A body\n")
    src_b = wiki / "15de74cc-orca.md"
    _uid_wiki_page(src_b, uid="15de74cc", name="ORCA", body="B body\n")
    third = None
    if with_third:
        third = wiki / "dde43798-orca.md"
        _uid_wiki_page(third, uid="dde43798", name="ORCA", body="C body\n")
    return wiki, canonical, src_a, src_b, third


_ORCA_ARGS = (
    "--into",
    "63c79893-orca.md",
    "--source",
    "11f97c0c-orca.md",
    "--source",
    "15de74cc-orca.md",
)


def test_sources_sharing_slug_key_fold_on_canonical_stem(tmp_path: Path) -> None:
    """A and B share the slug but are sources: not ambiguous, but the fold is
    keyed on the canonical page's filename stem (issue athenaeum#4043)."""
    wiki, canonical, _a, _b, _c = _orca_wiki(tmp_path, with_third=False)
    rc, plan = _propose(tmp_path, *_ORCA_ARGS, "--apply")
    assert rc == 0, plan
    assert plan["merge_target_name"] == "63c79893-orca"
    assert plan["display_name"] == "ORCA"
    assert any("11f97c0c-orca.md" in n and "63c79893-orca" in n for n in plan["notes"])
    queued = parse_pending_merges(wiki / "_pending_merges.md")[0]
    assert queued.merge_target_name == "63c79893-orca"
    assert queued.display_name == "ORCA"
    assert queued.write_kind == "fold-into-existing"


def _approve_only_proposal(wiki: Path) -> dict:
    merges_path = wiki / "_pending_merges.md"
    queued = parse_pending_merges(merges_path)[0]
    return resolve_merge(merges_path, queued.id, "approve", store=_wiki_store(wiki))


def _assert_folded_into(page: Path, canonical: Path) -> None:
    meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert is_tombstone(meta), page.name
    assert tombstone_target(meta) == canonical.stem, page.name


def _assert_live(page: Path) -> None:
    meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
    assert not is_tombstone(meta), page.name


def test_source_with_lower_uid_prefix_is_tombstoned_not_the_canonical(
    tmp_path: Path,
) -> None:
    """Issue athenaeum#4043: both sources sort before the canonical page. The
    approve keeps the page named by --into and tombstones the sources."""
    wiki, canonical, src_a, src_b, _c = _orca_wiki(tmp_path, with_third=False)
    init_git_repo(wiki)
    rc, plan = _propose(tmp_path, *_ORCA_ARGS, "--apply")
    assert rc == 0, plan

    result = _approve_only_proposal(wiki)
    assert result["ok"] is True, result
    _assert_live(canonical)
    assert "CANON body" in canonical.read_text(encoding="utf-8")
    _assert_folded_into(src_a, canonical)
    _assert_folded_into(src_b, canonical)


def test_bare_slug_source_is_tombstoned_not_the_canonical(tmp_path: Path) -> None:
    """Issue athenaeum#4043: the source is the bare-slug file, which
    ``find_identity_pages`` always returns first."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "63c79893-orca.md"
    _uid_wiki_page(canonical, uid="63c79893", name="ORCA", body="CANON body\n")
    bare = wiki / "orca.md"
    _wiki_page(bare, name="ORCA", body="bare body\n")
    init_git_repo(wiki)

    rc, plan = _propose(tmp_path, "--into", "63c79893-orca.md", "--source", "orca.md", "--apply")
    assert rc == 0, plan
    assert plan["merge_target_name"] == "63c79893-orca"

    result = _approve_only_proposal(wiki)
    assert result["ok"] is True, result
    _assert_live(canonical)
    assert "CANON body" in canonical.read_text(encoding="utf-8")
    _assert_folded_into(bare, canonical)


def test_bare_slug_canonical_with_same_slug_uid_source_keyed_on_name(
    tmp_path: Path,
) -> None:
    """A bare-slug canonical is already the first candidate for its slug, so
    the key stays the page's name and the uid source is tombstoned."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "orca.md"
    _wiki_page(canonical, name="ORCA", body="CANON body\n")
    src = wiki / "11f97c0c-orca.md"
    _uid_wiki_page(src, uid="11f97c0c", name="ORCA", body="A body\n")
    init_git_repo(wiki)

    rc, plan = _propose(tmp_path, "--into", "orca.md", "--source", "11f97c0c-orca.md", "--apply")
    assert rc == 0, plan
    assert plan["merge_target_name"] == "ORCA"
    assert plan["notes"] == []

    result = _approve_only_proposal(wiki)
    assert result["ok"] is True, result
    _assert_live(canonical)
    _assert_folded_into(src, canonical)


def test_source_collision_with_unresolvable_stem_is_refused(tmp_path: Path) -> None:
    """Issue athenaeum#4043: a source shares the slug and the canonical's
    stem does not resolve back to it (``slugify`` rewrites the ``_``), so the
    fold cannot be keyed on the canonical page and is refused."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "63c7_9893-orca.md"
    _uid_wiki_page(canonical, uid="63c7_9893", name="ORCA", body="CANON body\n")
    src = wiki / "11f97c0c-orca.md"
    _uid_wiki_page(src, uid="11f97c0c", name="ORCA", body="A body\n")

    rc, payload = _propose(tmp_path, "--into", "63c7_9893-orca.md", "--source", "11f97c0c-orca.md")
    assert rc == 2
    assert payload["ok"] is False
    assert "is ambiguous" in payload["error"]
    assert "11f97c0c-orca.md" in payload["error"]
    assert "refusing to guess which page is canonical" in payload["error"]
    assert not (wiki / "_pending_merges.md").exists()


def test_proposal_queued_before_fix_is_refused_on_approve(tmp_path: Path) -> None:
    """Issue athenaeum#4043: a proposal keyed on the shared NAME (the shape
    ``propose-fold`` queued before the fix) would resolve to the source that
    sorts first. Approve refuses and writes nothing."""
    from athenaeum.pending_merges import write_pending_merge

    wiki, canonical, src_a, src_b, _c = _orca_wiki(tmp_path, with_third=False)
    init_git_repo(wiki)
    merges_path = wiki / "_pending_merges.md"
    write_pending_merge(
        merges_path,
        merge_target_name="ORCA",
        sources=[str(canonical), str(src_a), str(src_b)],
        rationale="queued before athenaeum#4043",
        draft_merged_body=canonical.read_text(encoding="utf-8"),
        confidence=1.0,
        store=_wiki_store(wiki),
    )
    before = {p.name: p.read_bytes() for p in wiki.iterdir() if p.is_file()}

    result = _approve_only_proposal(wiki)
    assert result["ok"] is False, result
    assert result["error_code"] == "fold_target_is_source"
    assert "11f97c0c-orca.md" in result["message"]
    after = {p.name: p.read_bytes() for p in wiki.iterdir() if p.is_file()}
    assert after == before
    assert parse_pending_merges(merges_path)[0].resolved is False


def test_stem_named_canonical_listed_second_still_approves(tmp_path: Path) -> None:
    """The approve-time guard (issue athenaeum#4043) leaves alone a proposal
    that names its target by exact filename stem, whatever the source order:
    the reversible-verdict auto-apply writes ``sources=[a, b]`` with the
    canonical on either side and ``merge_target_name=canonical.stem``."""
    from athenaeum.pending_merges import write_pending_merge

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "orca.md"
    _wiki_page(canonical, name="ORCA", body="CANON body\n")
    other = wiki / "11f97c0c-orca.md"
    _uid_wiki_page(other, uid="11f97c0c", name="ORCA", body="A body\n")
    init_git_repo(wiki)
    write_pending_merge(
        wiki / "_pending_merges.md",
        merge_target_name=canonical.stem,
        sources=[str(other), str(canonical)],
        rationale="auto-apply shape",
        draft_merged_body=canonical.read_text(encoding="utf-8"),
        confidence=1.0,
        store=_wiki_store(wiki),
    )

    result = _approve_only_proposal(wiki)
    assert result["ok"] is True, result
    _assert_live(canonical)
    _assert_folded_into(other, canonical)


def test_live_same_slug_page_keys_fold_on_filename_stem(tmp_path: Path) -> None:
    """AC2: a third live same-slug page C -> stem-keyed, display_name, note."""
    wiki, canonical, _a, _b, third = _orca_wiki(tmp_path, with_third=True)

    rc, plan = _propose(tmp_path, *_ORCA_ARGS)
    assert rc == 0, plan
    assert plan["merge_target_name"] == "63c79893-orca"
    assert plan["display_name"] == "ORCA"
    assert plan["write_kind"] == "fold-into-existing"
    assert any("dde43798-orca.md" in n and "63c79893-orca" in n for n in plan["notes"])
    assert "dde43798-orca.md" in plan["rationale"]
    assert "63c79893-orca" in plan["rationale"]  # the stem key is named too
    assert not (wiki / "_pending_merges.md").exists()

    rc, plan = _propose(tmp_path, *_ORCA_ARGS, "--apply")
    assert rc == 0, plan
    text = (wiki / "_pending_merges.md").read_text(encoding="utf-8")
    assert 'Merge: "63c79893-orca"' in text
    queued = parse_pending_merges(wiki / "_pending_merges.md")[0]
    assert queued.merge_target_name == "63c79893-orca"
    assert queued.display_name == "ORCA"
    assert queued.write_kind == "fold-into-existing"
    assert "dde43798-orca.md" in queued.rationale
    assert third is not None


def test_stem_keyed_proposal_approves_and_leaves_third_page_untouched(
    tmp_path: Path,
) -> None:
    """AC3 + AC6: approve folds A and B, canonical body == --draft-file, C untouched."""
    wiki, canonical, src_a, src_b, third = _orca_wiki(tmp_path, with_third=True)
    assert third is not None
    third_before = third.read_text(encoding="utf-8")
    draft = _op(tmp_path) / "draft.md"
    draft_text = (
        "---\nuid: 63c79893\nname: ORCA\ntype: concept\n---\nMERGED draft body\n"
    )
    draft.write_text(draft_text, encoding="utf-8")
    init_git_repo(wiki)

    rc, plan = _propose(tmp_path, *_ORCA_ARGS, "--draft-file", str(draft), "--apply")
    assert rc == 0, plan
    merges_path = wiki / "_pending_merges.md"
    queued = parse_pending_merges(merges_path)[0]
    assert queued.draft_merged_body == draft_text.rstrip("\n")  # AC6 verbatim

    result = resolve_merge(merges_path, queued.id, "approve", store=_wiki_store(wiki))
    assert result["ok"] is True, result
    for src in (src_a, src_b):
        assert is_tombstone(parse_frontmatter(src.read_text(encoding="utf-8"))[0])
    # The fold appends source aliases to the frontmatter; the body is the draft's.
    _, canon_body = parse_frontmatter(canonical.read_text(encoding="utf-8"))
    assert canon_body.strip() == "MERGED draft body"
    assert third.read_text(encoding="utf-8") == third_before
    assert not (wiki / "orca.md").exists()  # no spurious bare-slug page minted
    assert not is_tombstone(parse_frontmatter(third_before)[0])


def test_bare_slug_canonical_with_uid_collision_still_refused(tmp_path: Path) -> None:
    """AC4: --into a bare slug with a colliding live uid page keeps the refusal."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    _wiki_page(wiki / "orca.md", name="ORCA", body="bare\n")
    _uid_wiki_page(wiki / "dde43798-orca.md", uid="dde43798", name="ORCA", body="C\n")
    _wiki_page(wiki / "dup.md", name="Dup", body="d\n")
    rc, payload = _propose(tmp_path, "--into", "orca", "--source", "dup")
    assert rc == 2
    assert payload["ok"] is False
    assert "is ambiguous" in payload["error"]
    assert "dde43798-orca.md" in payload["error"]
    assert not (wiki / "_pending_merges.md").exists()


def test_tombstone_into_still_refused_with_same_slug_pages(tmp_path: Path) -> None:
    """AC5: --into naming a tombstone is refused exactly as before."""
    wiki, _canonical, _a, _b, _c = _orca_wiki(tmp_path, with_third=True)
    _tombstone_page(
        wiki / "aaaa1111-orca.md", uid="aaaa1111", name="ORCA", into="63c79893-orca"
    )
    rc, payload = _propose(
        tmp_path, "--into", "aaaa1111-orca.md", "--source", "11f97c0c-orca.md"
    )
    assert rc == 2
    assert "tombstone" in payload["error"]


# ---------------------------------------------------------------------------
# Issue athenaeum#2122 (Quine follow-up to athenaeum#2119) — the stem-keyed fold's
# unreachable-stem refusal, and the --source/ambiguity error precedence.
# ---------------------------------------------------------------------------


def test_underscore_uid_canonical_hits_unreachable_stem_refusal(tmp_path: Path) -> None:
    """AC1: a uid containing `_` (e.g. ``63c7_9893``) passes
    ``filename_slug_by_uid`` -- the SLUG part (``orca``) is slug-stable -- but
    the re-derived stem check does not, because ``slugify(stem)`` turns `_`
    into `-` while the real filename keeps the `_`: ``slugify("63c7_9893-orca")``
    is ``"63c7-9893-orca"``, which never names an existing file. The guard at
    the bottom of the stem-keyed fold path (``_cmd_merges.py``, around
    ``stem_path.resolve() != into_path or classify_write_kind(...) !=
    "fold-into-existing"``) must refuse rather than guess. Quine's mutation
    battery on athenaeum#2119 found this exact branch reachable but untested: forcing
    that condition to ``False`` left all 53 shipped tests green (measured at
    worktree head b8c5cb69; re-confirmed at 2e5363d per this issue).

    Deliberately an underscore, not uppercase: a case-insensitive filesystem
    (macOS default) would fold an uppercase variant back onto a lowercase
    name and make this fixture flaky.
    """
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    canonical = wiki / "63c7_9893-orca.md"
    _uid_wiki_page(canonical, uid="63c7_9893", name="ORCA", body="CANON body\n")
    # A second live page sharing the "orca" slug makes the target ambiguous,
    # which is what reaches the stem-fallback guard in the first place.
    third = wiki / "dde43798-orca.md"
    _uid_wiki_page(third, uid="dde43798", name="ORCA", body="C body\n")
    src = wiki / "dup.md"
    _wiki_page(src, name="Dup", body="d\n")

    rc, payload = _propose(tmp_path, "--into", "63c7_9893-orca.md", "--source", "dup")

    assert rc == 2
    assert payload["ok"] is False
    assert "is ambiguous" in payload["error"]
    assert "dde43798-orca.md" in payload["error"]
    assert "does not resolve to 63c7_9893-orca.md" in payload["error"]
    assert "refusing to guess which page is canonical" in payload["error"]
    assert not (wiki / "_pending_merges.md").exists()


def test_unresolvable_source_wins_over_bare_slug_ambiguity_error(tmp_path: Path) -> None:
    """AC3: pins the athenaeum#2119 error-precedence change. ``--source`` refs are
    resolved (and can fail) before the bare-slug ambiguity check ever runs --
    an unresolvable ``--source`` must report ITS OWN error, never the
    ambiguity error, even when ``--into`` would otherwise hit the
    ambiguous-bare-slug refusal once sources resolved."""
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    _wiki_page(wiki / "orca.md", name="ORCA", body="bare\n")
    _uid_wiki_page(wiki / "dde43798-orca.md", uid="dde43798", name="ORCA", body="C\n")

    rc, payload = _propose(tmp_path, "--into", "orca", "--source", "does-not-exist")

    assert rc == 2
    assert payload["ok"] is False
    assert "--source" in payload["error"]
    assert "is not an existing wiki page" in payload["error"]
    assert "is ambiguous" not in payload["error"]
    assert not (wiki / "_pending_merges.md").exists()
