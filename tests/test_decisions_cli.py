"""Tests for `athenaeum decisions {list,next,count}` (issue athenaeum#401).

The unified "human decisions needed" list: pending questions AND merges in
one queue, each tagged by type, oldest first.
"""

from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main as cli_main


def _write_questions(wiki: Path) -> None:
    (wiki / "_pending_questions.md").write_text(
        "# Pending Questions\n\n"
        '## [2026-07-01] Entity: "Acme Corp" (from sessions/x.md)\n'
        "- [ ] Is Acme still Series A?\n"
        "**Conflict type**: principled\n"
        "**Description**: two conflicting statements\n"
        "**Proposed resolution**: keep_a\n"
        "**Confidence**: 0.90\n"
        "\n---\n\n"
        '## [2026-07-10] Entity: "Done Co" (from sessions/y.md)\n'
        "- [x] Already answered?\n"
        "**Conflict type**: principled\n"
        "**Description**: resolved\n",
        encoding="utf-8",
    )


def _write_merges(wiki: Path) -> None:
    src = wiki / "aa11bb22-lean-startup.md"
    src.write_text(
        "---\nname: Lean Startup\ntype: concept\n---\n"
        "Build-measure-learn loop.\n",
        encoding="utf-8",
    )
    (wiki / "_pending_merges.md").write_text(
        "# Pending Merges\n\n"
        '## [2026-06-20] Merge: "startup"\n'
        f"- [ ] Approve this merge? Sources: {src.name}\n"
        "**Rationale**: overlap\n"
        "**Sources**:\n"
        f"- {src}\n"
        "**Confidence**: 0.84\n"
        "**Draft**:\n```markdown\nx\n```\n",
        encoding="utf-8",
    )


@pytest.fixture
def knowledge_root(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    _write_questions(wiki)
    _write_merges(wiki)
    return tmp_path


def _run(argv: list[str]) -> tuple[int, str]:
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli_main(argv)
    return rc, buf.getvalue()


def test_count_text(knowledge_root: Path) -> None:
    rc, out = _run(["decisions", "count", "--path", str(knowledge_root)])
    assert rc == 0
    # 1 unanswered question + 1 unresolved merge (resolved [x] excluded).
    assert "2 decisions pending (1 question, 1 merge" in out
    assert "oldest" in out and "d)" in out


def test_count_json(knowledge_root: Path) -> None:
    rc, out = _run(["decisions", "count", "--path", str(knowledge_root), "--json"])
    assert rc == 0
    payload = json.loads(out)
    assert payload["count"] == 2
    assert payload["questions"] == 1
    assert payload["merges"] == 1
    assert payload["oldest"] == "2026-06-20"  # the merge is older
    assert isinstance(payload["oldest_age_days"], int)


def test_scan_retractions_empty(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    rc, out = _run(["decisions", "scan-retractions", "--path", str(tmp_path), "--json"])
    assert rc == 0
    assert json.loads(out) == {"flagged": 0, "items": []}


def test_scan_retractions_flags_and_surfaces_in_queue(store: Any, tmp_path: Path) -> None:
    from athenaeum.merge_provenance import record_merge_provenance
    from athenaeum.pii import append_supersession, contacts_surface_root
    from athenaeum.storage import load_config

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    record_merge_provenance(
        wiki,
        merge_id="m1",
        write_kind="create-merged",
        canonical_slug="topic",
        source_paths=["obs-1"],
    )
    contacts_root = contacts_surface_root(store, load_config(tmp_path))
    append_supersession(
        contacts_root, retracts="obs-1", reason="bad source", at="2026-07-24T00:00:00Z"
    )

    rc, out = _run(["decisions", "scan-retractions", "--path", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(out)
    assert payload["flagged"] == 1
    assert payload["items"][0]["merge_id"] == "m1"

    # Now the unified count reflects the retraction item.
    rc, out = _run(["decisions", "count", "--path", str(tmp_path), "--json"])
    assert json.loads(out)["retractions"] == 1

    # And a re-scan is idempotent — nothing newly flagged.
    rc, out = _run(["decisions", "scan-retractions", "--path", str(tmp_path), "--json"])
    assert json.loads(out)["flagged"] == 0


def test_count_empty(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    rc, out = _run(["decisions", "count", "--path", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(out)
    assert payload == {
        "count": 0,
        "answerable": 0,
        "unanswerable": 0,
        "held": 0,
        "not_offered": 0,
        "by_type": {},
        "questions": 0,
        "merges": 0,
        "retractions": 0,
        "audits": 0,
        "confirmations": 0,
        "oldest": None,
        "oldest_age_days": None,
        "hidden": 0,
    }


def test_count_empty_text(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    rc, out = _run(["decisions", "count", "--path", str(tmp_path)])
    assert rc == 0
    assert out.strip() == "0 decisions pending"


def test_count_warns_about_malformed_block_at_most_once_across_repeated_calls(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Issue athenaeum#2516: `decisions count` parses `_pending_questions.md`
    # on every call (`list_pending_decisions` -> `migrate_legacy_queues` ->
    # `parse_pending_questions`). A long-lived caller invoking it many times
    # in one process (e.g. the MCP server answering repeated queue-status
    # requests during one interactive session) must see one malformed
    # block's warning fire once total across every call, not once per call
    # — and the real count must still print correctly on every call.
    import athenaeum.answers as answers_module

    # This test specifically asserts the warn-once dedupe behaviour, so (like
    # test_answers.py's own dedupe test) it resets the process-global dedupe
    # set itself rather than relying on test order — the dedupe set is
    # process-lifetime by design (that's the whole point of the fix), so an
    # earlier test's unrelated malformed-block encounter must not leak in.
    monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    (wiki / "_pending_questions.md").write_text(
        "# Pending Questions\n\n"
        '## [2026-07-01] Entity: "Acme Corp" (from sessions/x.md)\n'
        "- [ ] Is Acme still Series A?\n"
        "**Conflict type**: principled\n"
        "**Description**: two conflicting statements\n"
        "\n---\n\n"
        "## Not a real header\n"
        "- [ ] garbled\n"
        "**Conflict type**: ???\n",
        encoding="utf-8",
    )

    for _ in range(5):
        rc, out = _run(["decisions", "count", "--path", str(tmp_path)])
        assert rc == 0
        # The malformed block never counts as a pending decision.
        assert "1 decision pending (1 question, 0 merges" in out

    err = capsys.readouterr().err
    assert err.count("malformed header") == 1


def test_list_unified_oldest_first(knowledge_root: Path) -> None:
    rc, out = _run(["decisions", "list", "--path", str(knowledge_root), "--json"])
    assert rc == 0
    payload = json.loads(out)
    assert [d["type"] for d in payload] == ["merge", "question"]  # 06-20 before 07-01
    assert payload[0]["confidence"] == 0.84
    assert payload[1]["confidence"] is None
    # Every item has the common fields.
    for d in payload:
        assert set(d) >= {"type", "id", "created_at", "summary", "confidence", "payload"}


def test_list_excludes_resolved(knowledge_root: Path) -> None:
    rc, out = _run(["decisions", "list", "--path", str(knowledge_root), "--json"])
    payload = json.loads(out)
    summaries = " ".join(d["summary"] for d in payload)
    assert "Already answered?" not in summaries


def test_list_with_proposal(knowledge_root: Path) -> None:
    rc, out = _run(
        ["decisions", "list", "--path", str(knowledge_root), "--with-proposal", "--json"]
    )
    payload = json.loads(out)
    question = next(d for d in payload if d["type"] == "question")
    assert "**Proposed resolution**: keep_a" in question["payload"]["proposal"]


def test_list_limit(knowledge_root: Path) -> None:
    rc, out = _run(
        ["decisions", "list", "--path", str(knowledge_root), "--limit", "1", "--json"]
    )
    payload = json.loads(out)
    assert len(payload) == 1
    assert payload[0]["type"] == "merge"  # oldest


def test_next_returns_oldest(knowledge_root: Path) -> None:
    rc, out = _run(["decisions", "next", "--path", str(knowledge_root), "--json"])
    assert rc == 0
    decision = json.loads(out)
    assert decision["type"] == "merge"
    assert decision["created_at"] == "2026-06-20"


def test_next_empty_null(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    rc, out = _run(["decisions", "next", "--path", str(tmp_path), "--json"])
    assert rc == 0
    assert json.loads(out) is None


def test_next_text(knowledge_root: Path) -> None:
    rc, out = _run(["decisions", "next", "--path", str(knowledge_root)])
    assert rc == 0
    assert "merge" in out
    assert "Lean Startup" in out


def test_list_text(knowledge_root: Path) -> None:
    rc, out = _run(["decisions", "list", "--path", str(knowledge_root)])
    assert rc == 0
    assert "Lean Startup" in out
    assert "Is Acme still Series A?" in out


@pytest.fixture
def home_knowledge(
    knowledge_root: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Point ``~/knowledge`` (the default ``--path``) at the fixture root."""
    home = tmp_path_factory.mktemp("home")
    (home / "knowledge").symlink_to(knowledge_root, target_is_directory=True)
    monkeypatch.setenv("HOME", str(home))
    return knowledge_root


def test_bare_decisions_equals_list(home_knowledge: Path) -> None:
    """Issue athenaeum#3387: bare ``decisions`` is ``decisions list`` with defaults."""
    rc_list, out_list = _run(["decisions", "list"])
    rc_bare, out_bare = _run(["decisions"])
    assert rc_list == 0
    assert "Lean Startup" in out_list  # non-trivial: a pending decision exists
    assert (rc_bare, out_bare) == (rc_list, out_list)


def test_bare_decisions_empty_queue(
    tmp_path: Path,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    (tmp_path / "wiki").mkdir()
    home = tmp_path_factory.mktemp("home")
    (home / "knowledge").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv("HOME", str(home))
    rc, out = _run(["decisions"])
    assert rc == 0
    assert out.strip() == "0 decisions pending"


def test_unknown_subcommand_still_errors() -> None:
    with pytest.raises(SystemExit) as exc:
        _run(["decisions", "no-such-verb"])
    assert exc.value.code == 2


def test_list_empty_text(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    rc, out = _run(["decisions", "list", "--path", str(tmp_path)])
    assert rc == 0
    assert out.strip() == "0 decisions pending"


def test_list_warns_on_duplicate_decision_ids(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Issue athenaeum#2517 AC3: two pending items sharing one id warn.

    `mint_unique_block_id` is the WRITE-side fix — it only guards the file
    it is itself writing to at the time. Two byte-identical blocks landing
    in the same file some other way (a hand edit, a pre-athenaeum#2517 file,
    a merge of two files) are exactly what this read-path check exists to
    catch. The warning must land on stderr (never stdout), so `--json`'s
    stdout payload is never corrupted by it.
    """
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    block = (
        '## [2026-07-01] Entity: "Acme Corp" (from sessions/x.md)\n'
        "- [ ] Is Acme still Series A?\n"
        "**Conflict type**: principled\n"
        "**Description**: two conflicting statements\n"
    )
    (wiki / "_pending_questions.md").write_text(
        "# Pending Questions\n\n" + block + "\n---\n\n" + block,
        encoding="utf-8",
    )

    rc, out = _run(["decisions", "list", "--path", str(tmp_path), "--json"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "athenaeum#2517" in err
    assert "duplicate decision id" in err
    # The duplicate pair shares exactly one id -- it should be named once.
    payload = json.loads(out)
    ids = [d["id"] for d in payload]
    assert len(ids) == 2
    assert ids[0] == ids[1]
    assert ids[0] in err


def test_list_no_warning_when_ids_are_unique(
    knowledge_root: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No duplicate ids in the fixture -- no warning (the common case)."""
    rc, _ = _run(["decisions", "list", "--path", str(knowledge_root), "--json"])
    assert rc == 0
    err = capsys.readouterr().err
    assert "athenaeum#2517" not in err
    assert "duplicate decision id" not in err


def test_list_text_with_proposal_renders_proposal(knowledge_root: Path) -> None:
    rc, out = _run(
        ["decisions", "list", "--path", str(knowledge_root), "--with-proposal"]
    )
    assert rc == 0
    assert "proposal:" in out
    assert "**Proposed resolution**: keep_a" in out


def test_questions_only(tmp_path: Path) -> None:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    _write_questions(wiki)
    rc, out = _run(["decisions", "count", "--path", str(tmp_path), "--json"])
    payload = json.loads(out)
    assert payload["questions"] == 1
    assert payload["merges"] == 0


# ---------------------------------------------------------------------------
# `athenaeum decisions raise-confirmation` (issue athenaeum#1290) — the CLI
# half of AC1, the CLI counterpart to the MCP raise_decision tool's
# kind="confirmation" path.
# ---------------------------------------------------------------------------

_RAISE_ARGV = [
    "--raiser",
    "dijkstra-lane-1290",
    "--repo",
    "Kromatic-Innovation/athenaeum",
    "--issue-ref",
    "1290",
    "--narrowed-scope",
    "only scalar fields",
    "--implemented-behavior",
    "extended raise_decision",
    "--alternative",
    "a parallel decision type",
]


def test_raise_confirmation_text(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    rc, out = _run(
        ["decisions", "raise-confirmation", "--path", str(tmp_path), *_RAISE_ARGV]
    )
    assert rc == 0
    assert out.startswith("confirmation raised: id=")


def test_raise_confirmation_json(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    rc, out = _run(
        [
            "decisions",
            "raise-confirmation",
            "--path",
            str(tmp_path),
            "--json",
            *_RAISE_ARGV,
        ]
    )
    assert rc == 0
    payload = json.loads(out)
    assert payload["ok"] is True
    assert payload["decision_id"]


def test_raise_confirmation_round_trips_through_list_and_count(
    tmp_path: Path,
) -> None:
    (tmp_path / "wiki").mkdir()
    rc, _ = _run(
        ["decisions", "raise-confirmation", "--path", str(tmp_path), *_RAISE_ARGV]
    )
    assert rc == 0

    rc, out = _run(["decisions", "count", "--path", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(out)
    assert payload["count"] == 1
    assert payload["confirmations"] == 1

    rc, out = _run(["decisions", "list", "--path", str(tmp_path), "--json"])
    assert rc == 0
    items = json.loads(out)
    assert len(items) == 1
    assert items[0]["type"] == "confirmation"
    assert items[0]["payload"]["raiser"] == "dijkstra-lane-1290"

    rc, out = _run(["decisions", "next", "--path", str(tmp_path)])
    assert rc == 0
    assert "confirmation" in out
    assert "dijkstra-lane-1290" in out


def test_raise_confirmation_missing_arg_is_argparse_error(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    argv_without_alternative = _RAISE_ARGV[:-2]  # drop --alternative and its value
    with pytest.raises(SystemExit):
        _run(
            [
                "decisions",
                "raise-confirmation",
                "--path",
                str(tmp_path),
                *argv_without_alternative,
            ]
        )


def test_raise_confirmation_blank_required_field_is_reported_not_written(
    tmp_path: Path,
) -> None:
    """argparse only checks PRESENCE; a whitespace-only value passes argparse
    but is refused by raise_pending_question's own validation."""
    (tmp_path / "wiki").mkdir()
    argv = list(_RAISE_ARGV)
    idx = argv.index("--raiser")
    argv[idx + 1] = "   "
    rc, out = _run(
        ["decisions", "raise-confirmation", "--path", str(tmp_path), "--json", *argv]
    )
    assert rc == 1
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["error_code"] == "missing_confirmation_field"
    assert not (tmp_path / "wiki" / "_pending_questions.md").exists()


def test_challenge_coordinate_stale_marks_named_pairs_only(store: Any, tmp_path: Path) -> None:
    """`athenaeum decisions challenge-coordinate <id>` stale-marks every
    live verdict whose basis.coord_origins names the id, and leaves an
    unrelated verdict (a DIFFERENT answer id) untouched (issue
    athenaeum#1994, the first production caller of
    `verdicts.select_stale_for_coordinate_challenged`)."""
    from athenaeum.storage.runlock import RunLock
    from athenaeum.verdicts import Basis, append_verdict, build_verdict_entry, iter_live_entries

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    with RunLock(tmp_path) as lock:
        challenged = build_verdict_entry(
            "page-a",
            "page-b",
            "distinct",
            basis=Basis(coord_origins={"subject": "answer-1"}),
            decided_by="comparator",
        )
        append_verdict(store, challenged, lock=lock)

        unrelated = build_verdict_entry(
            "page-c",
            "page-d",
            "distinct",
            basis=Basis(coord_origins={"subject": "answer-2"}),
            decided_by="comparator",
        )
        append_verdict(store, unrelated, lock=lock)

    rc, out = _run(
        ["decisions", "challenge-coordinate", "answer-1", "--path", str(tmp_path), "--json"]
    )
    assert rc == 1
    payload = json.loads(out)
    assert payload == {
        "ok": False,
        "answer_id": "answer-1",
        "marked_stale": 1,
        "pairs": ["page-a+page-b"],
        "values": {
            "status": "not-recorded",
            "left": 0,
            "restored": [],
            "removed": [],
            "unchanged": [],
            "withdrawn": [],
            "kept": [],
        },
    }

    entries = {e.pair: e for _, e in iter_live_entries(store)}
    assert entries["page-a+page-b"].stale is True
    assert entries["page-c+page-d"].stale is False


def test_challenge_coordinate_no_match_is_a_clean_noop(tmp_path: Path) -> None:
    (tmp_path / "wiki").mkdir()
    rc, out = _run(["decisions", "challenge-coordinate", "no-such-id", "--path", str(tmp_path)])
    assert rc == 0
    assert "no live verdict names" in out


def test_challenge_coordinate_already_stale_is_distinct_from_no_match(
    store: Any, tmp_path: Path
) -> None:
    """Seer finding on PR athenaeum#2010: `marked_stale == 0` means EITHER
    "nothing matched" OR "everything matching was already stale" -- two
    different facts. The CLI text output must not conflate them."""
    from athenaeum.storage.runlock import RunLock
    from athenaeum.verdicts import Basis, append_verdict, build_verdict_entry, mark_pairs_stale

    wiki = tmp_path / "wiki"
    wiki.mkdir()
    with RunLock(tmp_path) as lock:
        entry = build_verdict_entry(
            "page-a",
            "page-b",
            "distinct",
            basis=Basis(coord_origins={"subject": "answer-1"}),
            decided_by="comparator",
        )
        append_verdict(store, entry, lock=lock)
        # Already stale BEFORE the challenge (e.g. some other invalidation
        # wave already marked it).
        mark_pairs_stale(store, {"page-a+page-b": "unrelated reason"}, lock=lock)

    rc, out = _run(
        ["decisions", "challenge-coordinate", "answer-1", "--path", str(tmp_path)]
    )
    assert rc == 1
    assert "already stale" in out
    assert "page-a+page-b" in out
    assert "no live verdict names" not in out
