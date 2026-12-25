"""Tests for athenaeum.answers — pending-question answer ingestion."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum.answers import (
    PendingQuestion,
    ingest_answers,
    list_unanswered,
    parse_pending_questions,
    resolve_by_id,
)
from tests.store_support import queue_store


def _store(root: Path) -> Any:
    """The store of the knowledge root *root* (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


def _raw_store(raw: Path) -> Any:
    """The store whose raw side is *raw*: ``<root>/raw``."""
    assert raw.name == "raw"
    return _store(raw.parent)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _block(
    *,
    date: str = "2026-04-20",
    entity: str = "Acme Corp",
    source: str = "sessions/20240406T120000Z-aabb0011.md",
    checkbox: str = "[ ]",
    question: str = "Is Acme still Series A after the 2026 recap?",
    conflict_type: str = "principled",
    description: str = "Wiki says Series A; new raw implies Series B.",
    answer: str = "",
) -> str:
    block = (
        f'## [{date}] Entity: "{entity}" (from {source})\n'
        f"- {checkbox} {question}\n"
        f"**Conflict type**: {conflict_type}\n"
        f"**Description**: {description}\n"
    )
    if answer:
        block += f"\n{answer}\n"
    return block


@pytest.fixture
def pending_path(tmp_path: Path) -> Path:
    wiki = tmp_path / "wiki"
    wiki.mkdir()
    return wiki / "_pending_questions.md"


@pytest.fixture
def raw_root(tmp_path: Path) -> Path:
    raw = tmp_path / "raw"
    raw.mkdir()
    # Issue athenaeum#1804: the default `_block()` source ref must resolve so
    # existing round-trip / idempotency / quiet-flag / dedup tests exercise
    # their own intent instead of tripping the new "source class, non-empty
    # answer, zero resolved refs" hold path this issue adds. A test that
    # specifically wants an unresolvable ref uses a different `source=`.
    sessions = raw / "sessions"
    sessions.mkdir()
    (sessions / "20240406T120000Z-aabb0011.md").write_text(
        "Acme Corp raw session notes.\n", encoding="utf-8"
    )
    return raw


# ---------------------------------------------------------------------------
# parse_pending_questions
# ---------------------------------------------------------------------------


class TestParsePendingQuestions:
    def test_returns_empty_when_file_missing(self, pending_path: Path) -> None:
        assert parse_pending_questions(pending_path) == []

    def test_parses_single_unanswered_block(self, pending_path: Path) -> None:
        pending_path.write_text("# Pending Questions\n\n" + _block())
        parsed = parse_pending_questions(pending_path)
        assert len(parsed) == 1
        pq = parsed[0]
        assert pq.entity == "Acme Corp"
        assert pq.source == "sessions/20240406T120000Z-aabb0011.md"
        assert pq.question.startswith("Is Acme still")
        assert pq.conflict_type == "principled"
        assert "Series B" in pq.description
        assert pq.created_at == "2026-04-20"
        assert pq.answered is False
        assert pq.answer_lines == []
        assert len(pq.id) == 12

    def test_parses_answered_block_with_body(self, pending_path: Path) -> None:
        block = _block(
            checkbox="[x]",
            answer="They closed Series B in March 2026. Prior wiki is stale.",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        parsed = parse_pending_questions(pending_path)
        assert len(parsed) == 1
        pq = parsed[0]
        assert pq.answered is True
        assert any("Series B in March" in line for line in pq.answer_lines)

    def test_id_stable_across_runs(self, pending_path: Path) -> None:
        pending_path.write_text("# Pending Questions\n\n" + _block())
        first = parse_pending_questions(pending_path)[0].id
        second = parse_pending_questions(pending_path)[0].id
        assert first == second

    def test_id_differs_between_blocks(self, pending_path: Path) -> None:
        content = (
            "# Pending Questions\n\n"
            + _block(entity="Acme Corp")
            + "\n---\n\n"
            + _block(entity="Globex")
        )
        pending_path.write_text(content)
        parsed = parse_pending_questions(pending_path)
        assert len({pq.id for pq in parsed}) == 2

    def test_skips_malformed_header(
        self,
        pending_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import athenaeum.answers as answers_module

        # The malformed-header warn-once dedupe set (issue athenaeum#2516)
        # is process-global module state — reset it so an earlier test's
        # byte-identical malformed-block fixture can't mask this assertion
        # (mirrors the existing reset idiom for
        # ``wiki_dedupe._WIKI_FALLBACK_WARNED`` /
        # ``search._EMBED_TEXTS_NONE_WARNED``).
        monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

        content = (
            "# Pending Questions\n\n"
            "## Not a real header\n"
            "- [ ] some question\n"
            "**Conflict type**: ambiguous\n"
            "**Description**: desc\n"
        )
        pending_path.write_text(content)
        parsed = parse_pending_questions(pending_path)
        assert parsed == []
        err = capsys.readouterr().err
        assert "malformed header" in err

    def test_malformed_block_warns_once_across_many_parses_in_one_process(
        self,
        pending_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Issue athenaeum#2516: the real trigger is a long-lived process
        # (the MCP server, or any caller) parsing the SAME file many times
        # — one malformed block otherwise re-prints its warning once per
        # parse, flooding stderr with thousands of identical lines. Drive N
        # REAL parses in this one test process (not a mock) and assert the
        # warning fires exactly once total, not once per parse.
        import athenaeum.answers as answers_module

        # Reset ONCE, before the parse loop below — not inside it. The N
        # parses that follow are what this test is actually proving;
        # resetting here only neutralizes state left by an EARLIER,
        # unrelated test (same dedupe-set necessity as the sibling test
        # above), it does not participate in the dedup assertion itself.
        monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

        content = (
            "# Pending Questions\n\n"
            "## Not a real header\n"
            "- [ ] some question\n"
            "**Conflict type**: ambiguous\n"
            "**Description**: desc\n"
        )
        pending_path.write_text(content)

        for _ in range(50):
            parsed = parse_pending_questions(pending_path)
            assert parsed == []

        err = capsys.readouterr().err
        assert err.count("malformed header") == 1

    def test_distinct_malformed_blocks_each_warn_once(
        self,
        pending_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Two malformed blocks with genuinely different content must each
        # still get their own warning — the dedupe key is content-derived,
        # not a single global "already warned" flag.
        import athenaeum.answers as answers_module

        monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

        content = (
            "# Pending Questions\n\n"
            "## Not a real header one\n"
            "- [ ] some question\n"
            "**Conflict type**: ambiguous\n"
            "**Description**: desc one\n"
            "\n---\n\n"
            "## Not a real header two\n"
            "- [ ] another question\n"
            "**Conflict type**: ambiguous\n"
            "**Description**: desc two\n"
        )
        pending_path.write_text(content)

        for _ in range(3):
            parsed = parse_pending_questions(pending_path)
            assert parsed == []

        err = capsys.readouterr().err
        assert err.count("malformed header") == 2
        assert "Not a real header one" in err
        assert "Not a real header two" in err

    def test_malformed_block_warning_names_block_index(
        self,
        pending_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # AC: the warning must name where the block sits (here, its 1-based
        # position among the file's blocks) so the operator can find it.
        # The malformed block is second in the file.
        import athenaeum.answers as answers_module

        monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

        content = (
            "# Pending Questions\n\n"
            + _block(entity="Acme Corp")
            + "\n---\n\n"
            + "## Not a real header\n"
            + "- [ ] some question\n"
            + "**Conflict type**: ambiguous\n"
            + "**Description**: desc\n"
        )
        pending_path.write_text(content)
        parsed = parse_pending_questions(pending_path)
        assert len(parsed) == 1

        err = capsys.readouterr().err
        assert "block #2" in err

    def test_recovers_checkbox_less_block_with_description(
        self, pending_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A stray/legacy escalation writer that omits the `- [ ]` line still
        # produces a recoverable block when it carries a `**Description**:`.
        # The parser must synthesize a checkbox from the description's first
        # line rather than silently dropping the block forever.
        content = (
            "# Pending Questions\n\n"
            '## [2026-04-20] Entity: "Acme" (from sessions/x.md)\n'
            "**Conflict type**: principled\n"
            "**Description**: Wiki says Series A; new raw implies Series B.\n"
        )
        pending_path.write_text(content)
        parsed = parse_pending_questions(pending_path)
        assert len(parsed) == 1
        pq = parsed[0]
        assert pq.entity == "Acme"
        assert pq.answered is False
        # Question synthesized from the first line of the description.
        assert pq.question == "Wiki says Series A; new raw implies Series B."
        assert pq.conflict_type == "principled"
        assert "Series B" in pq.description
        # The recovered raw_block now carries a real `- [ ]` line so the
        # repair persists across file rewrites (no relapse to skipped).
        assert "- [ ] " in pq.raw_block
        err = capsys.readouterr().err
        assert "synthesized checkbox from description" in err

    def test_recovered_block_persists_checkbox_through_resolve(
        self, pending_path: Path
    ) -> None:
        # End-to-end: a checkbox-less block should be answerable via
        # resolve_by_id, and the rewritten file must retain the checkbox so
        # a subsequent parse sees a normal block (no relapse).
        content = (
            "# Pending Questions\n\n"
            '## [2026-04-20] Entity: "Acme" (from sessions/x.md)\n'
            "**Conflict type**: principled\n"
            "**Description**: Series A vs Series B?\n"
        )
        pending_path.write_text(content)
        pq = parse_pending_questions(pending_path)[0]

        result = resolve_by_id(pending_path, pq.id, "Series B, closed March 2026.")
        assert result["ok"] is True

        # File now has a checked checkbox and the answer body.
        text = pending_path.read_text()
        assert "- [x] Series A vs Series B?" in text
        assert "Series B, closed March 2026." in text

        # Re-parse: block is well-formed and answered (no skip warning).
        reparsed = parse_pending_questions(pending_path)
        assert len(reparsed) == 1
        assert reparsed[0].answered is True

    def test_skips_block_without_checkbox_or_description(
        self, pending_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # No checkbox AND no description => no recoverable question => skip.
        content = (
            "# Pending Questions\n\n"
            '## [2026-04-20] Entity: "Acme" (from sessions/x.md)\n'
            "**Conflict type**: principled\n"
        )
        pending_path.write_text(content)
        parsed = parse_pending_questions(pending_path)
        assert parsed == []
        err = capsys.readouterr().err
        assert "without `- [ ]` line" in err

    def test_fenced_answer_with_hr_and_heading_is_not_split(
        self, pending_path: Path
    ) -> None:
        # Regression for athenaeum#527 (audit M11): the athenaeum#394 fence fix lived only in
        # pending_merges, so answers._split_blocks split naively on bare
        # ``---`` / ``## ``. A human whose answer contains a fenced block that
        # itself holds a ``---`` divider and a ``## `` heading had the block
        # split and the tail past the fence SILENTLY DROPPED — taking the
        # answer with it. With the shared fence-aware splitter the whole
        # answer, fence contents and all, survives as one block.
        content = (
            "# Pending Questions\n\n"
            '## [2026-04-20] Entity: "Acme Corp" '
            "(from sessions/20240406T120000Z-aabb0011.md)\n"
            "- [x] Is Acme still Series A after the 2026 recap?\n"
            "**Conflict type**: principled\n"
            "**Description**: Wiki says Series A; new raw implies Series B.\n"
            "\n"
            "Series B, closed March 2026. Example manifest:\n"
            "```yaml\n"
            "---\n"
            "name: acme\n"
            "## series metadata (a heading INSIDE the fenced answer)\n"
            "stage: series-b\n"
            "```\n"
            "That closes it — please file the update.\n"
        )
        pending_path.write_text(content)

        parsed = parse_pending_questions(pending_path)

        # Exactly one block — the fenced ``---`` / ``## `` did not spawn a
        # phantom second block that then gets dropped as malformed.
        assert len(parsed) == 1
        pq = parsed[0]
        assert pq.entity == "Acme Corp"
        assert pq.answered is True

        answer = "\n".join(pq.answer_lines)
        # The tail AFTER the fenced block — the part the old naive splitter
        # dropped — must survive.
        assert "That closes it — please file the update." in answer
        # And the fenced content itself (the divider + the in-fence heading)
        # round-trips verbatim rather than being treated as block delimiters.
        assert "## series metadata (a heading INSIDE the fenced answer)" in answer
        assert "stage: series-b" in answer

    def test_fenced_answer_does_not_leak_into_a_following_block(
        self, pending_path: Path
    ) -> None:
        # A second, well-formed block after a fenced answer must still be
        # recognized — the fenced ``## `` in the first block's answer must not
        # consume or mis-start the boundary of the block that follows.
        content = (
            "# Pending Questions\n\n"
            '## [2026-04-20] Entity: "Acme Corp" (from sessions/a.md)\n'
            "- [x] Series?\n"
            "**Conflict type**: principled\n"
            "**Description**: A vs B.\n"
            "\n"
            "Series B. See:\n"
            "```md\n"
            "## in-fence heading\n"
            "---\n"
            "```\n"
            "Done.\n"
            "\n"
            "---\n"
            "\n"
            '## [2026-04-21] Entity: "Globex" (from sessions/b.md)\n'
            "- [ ] Still HQ in Cypress Creek?\n"
            "**Conflict type**: ambiguous\n"
            "**Description**: Address changed?\n"
        )
        pending_path.write_text(content)

        parsed = parse_pending_questions(pending_path)
        assert [pq.entity for pq in parsed] == ["Acme Corp", "Globex"]
        acme = parsed[0]
        assert "Done." in "\n".join(acme.answer_lines)
        assert "## in-fence heading" in "\n".join(acme.answer_lines)


# ---------------------------------------------------------------------------
# ingest_answers — round-trip + idempotency + mixed state
# ---------------------------------------------------------------------------


class TestIngestAnswers:
    def test_noop_when_file_missing(self, pending_path: Path, raw_root: Path) -> None:
        assert ingest_answers(pending_path, _raw_store(raw_root)) == 0

    def test_noop_when_no_answered_blocks(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        pending_path.write_text("# Pending Questions\n\n" + _block())
        original = pending_path.read_text()
        assert ingest_answers(pending_path, _raw_store(raw_root)) == 0
        # File untouched, no archive created.
        assert pending_path.read_text() == original
        assert not (pending_path.parent / "_pending_questions_archive.md").exists()

    def test_round_trip_single_answer(self, pending_path: Path, raw_root: Path) -> None:
        answered = _block(
            checkbox="[x]",
            answer="They closed Series B in March 2026.",
        )
        pending_path.write_text("# Pending Questions\n\n" + answered)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1

        # Raw intake file exists with correct frontmatter.
        answer_files = list((raw_root / "answers").glob("*.md"))
        assert len(answer_files) == 1
        text = answer_files[0].read_text()
        assert "source: pending_question_answer" in text
        assert "original_source: raw/sessions/20240406T120000Z-aabb0011.md" in text
        assert "entity: Acme Corp" in text
        assert "resolved_at:" in text
        assert "Series B in March 2026" in text

        # Archive file contains the block.
        archive = pending_path.parent / "_pending_questions_archive.md"
        assert archive.exists()
        archive_text = archive.read_text()
        assert "Acme Corp" in archive_text
        assert "**Archived**:" in archive_text

        # Primary file no longer contains the answered block.
        primary_text = pending_path.read_text()
        assert "Acme Corp" not in primary_text
        assert "# Pending Questions" in primary_text

    def test_ingest_preserves_fenced_answer_through_the_ingest_path(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        # Regression for athenaeum#527 (audit M11) THROUGH the answers ingest path.
        # answers.py:732 applies a returned body by overwriting a source file,
        # so a truncation upstream of ingest is unrecoverable from the file. A
        # human answers with a fenced block containing a ``---`` divider and a
        # ``## `` heading; before the shared fence-aware splitter the answer was
        # split and its tail silently dropped. ingest must now carry the WHOLE
        # answer into the written raw intake file.
        answered = (
            '## [2026-04-20] Entity: "Acme Corp" '
            "(from sessions/20240406T120000Z-aabb0011.md)\n"
            "- [x] Is Acme still Series A after the 2026 recap?\n"
            "**Conflict type**: principled\n"
            "**Description**: Wiki says Series A; new raw implies Series B.\n"
            "\n"
            "correct_b — Series B, closed March 2026. Manifest:\n"
            "```yaml\n"
            "---\n"
            "name: acme\n"
            "## series metadata inside the fenced answer\n"
            "stage: series-b\n"
            "```\n"
            "That closes it — please file the update.\n"
        )
        pending_path.write_text("# Pending Questions\n\n" + answered)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        # The block is recognized as one answered question, not split into a
        # truncated block plus a dropped malformed fragment.
        assert count == 1

        answer_files = list((raw_root / "answers").glob("*.md"))
        assert len(answer_files) == 1
        raw_answer = answer_files[0].read_text()
        # The full answer — including everything AFTER the fenced block — is
        # preserved in the ingested raw intake, not truncated at the fence.
        assert "That closes it — please file the update." in raw_answer
        assert "## series metadata inside the fenced answer" in raw_answer
        assert "stage: series-b" in raw_answer

        # The archive keeps the block verbatim too (audit trail intact).
        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "That closes it — please file the update." in archive_text

    def test_mixed_state_leaves_unanswered_blocks(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        answered = _block(
            entity="Answered Co",
            checkbox="[x]",
            answer="Confirmed Series B.",
        )
        unanswered = _block(entity="Unanswered Co")
        pending_path.write_text(
            "# Pending Questions\n\n" + answered + "\n---\n\n" + unanswered
        )

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1

        primary_text = pending_path.read_text()
        assert "Unanswered Co" in primary_text
        assert "Answered Co" not in primary_text
        # Checkbox for unanswered preserved.
        assert "- [ ]" in primary_text

        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "Answered Co" in archive_text
        assert "Unanswered Co" not in archive_text

    def test_idempotent_rerun_is_noop(self, pending_path: Path, raw_root: Path) -> None:
        answered = _block(checkbox="[x]", answer="Confirmed.")
        pending_path.write_text("# Pending Questions\n\n" + answered)

        assert ingest_answers(pending_path, _raw_store(raw_root)) == 1
        # Second run — nothing answered remains.
        assert ingest_answers(pending_path, _raw_store(raw_root)) == 0
        # Still exactly one raw answer file.
        assert len(list((raw_root / "answers").glob("*.md"))) == 1

    def test_archive_newest_first(self, pending_path: Path, raw_root: Path) -> None:
        # First run: archive "First" block.
        first = _block(entity="First Co", checkbox="[x]", answer="answer one")
        pending_path.write_text("# Pending Questions\n\n" + first)
        ingest_answers(pending_path, _raw_store(raw_root))

        # Second run: add + archive "Second" block.
        second = _block(entity="Second Co", checkbox="[x]", answer="answer two")
        pending_path.write_text("# Pending Questions\n\n" + second)
        ingest_answers(pending_path, _raw_store(raw_root))

        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        second_pos = archive_text.find("Second Co")
        first_pos = archive_text.find("First Co")
        assert second_pos != -1 and first_pos != -1
        assert second_pos < first_pos  # newest-first

    def test_malformed_block_preserved_verbatim(
        self,
        pending_path: Path,
        raw_root: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        answered = _block(checkbox="[x]", answer="ok")
        malformed = (
            "## Not a real header\n" "- [x] garbled\n" "**Conflict type**: ???\n"
        )
        pending_path.write_text(
            "# Pending Questions\n\n" + answered + "\n---\n\n" + malformed
        )

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1

        # Malformed block survived in the primary file so the human can fix it.
        primary_text = pending_path.read_text()
        assert "Not a real header" in primary_text

    def test_quiet_suppresses_print_but_not_log_warning(
        self,
        pending_path: Path,
        raw_root: Path,
        capsys: pytest.CaptureFixture[str],
        caplog: pytest.LogCaptureFixture,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Issue athenaeum#1446: `ingest_answers(..., quiet=True)` threads
        # `quiet` down to `_parse_block`, which gates only the bare
        # `print(..., file=sys.stderr)` call. The `log.warning` records stay
        # unconditional at this layer — suppressing THEM by level is the
        # CLI's job (`cmd_ingest_answers`), not this function's, so that a
        # direct caller (or a `caplog`-based test like this one) still sees
        # them.
        import logging

        import athenaeum.answers as answers_module

        # Issue athenaeum#2516: this fixture's malformed block text is
        # byte-identical to the sibling test below (and to
        # test_cli.py's ``_write_mixed_corpus``) — reset the process-global
        # warn-once dedupe set so an earlier test's encounter with the same
        # content can't mask this one's own first-encounter assertions.
        monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

        answered = _block(checkbox="[x]", answer="ok")
        malformed = (
            "## Not a real header\n" "- [x] garbled\n" "**Conflict type**: ???\n"
        )
        pending_path.write_text(
            "# Pending Questions\n\n" + answered + "\n---\n\n" + malformed
        )
        caplog.set_level(logging.WARNING, logger="athenaeum.answers")

        count = ingest_answers(pending_path, _raw_store(raw_root), quiet=True)
        assert count == 1

        err = capsys.readouterr().err
        assert "malformed header" not in err

        messages = [r.getMessage() for r in caplog.records]
        assert any("malformed header" in m for m in messages)
        assert any("Preserving malformed" in m for m in messages)

    def test_default_quiet_false_preserves_full_output(
        self,
        pending_path: Path,
        raw_root: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # AC3 positive control at the library layer: the default (no
        # `quiet` argument) is unchanged — the print still fires.
        import athenaeum.answers as answers_module

        # Same byte-identical malformed-block content as the sibling test
        # above — reset so THIS test's own first encounter is what gets
        # asserted (issue athenaeum#2516).
        monkeypatch.setattr(answers_module, "_MALFORMED_BLOCK_WARNED", set())

        answered = _block(checkbox="[x]", answer="ok")
        malformed = (
            "## Not a real header\n" "- [x] garbled\n" "**Conflict type**: ???\n"
        )
        pending_path.write_text(
            "# Pending Questions\n\n" + answered + "\n---\n\n" + malformed
        )

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1

        err = capsys.readouterr().err
        assert "malformed header" in err

    def test_collision_safe_filenames(self, pending_path: Path, raw_root: Path) -> None:
        # Two answered blocks for the same entity resolved in one run should
        # not clobber each other's raw files.
        (raw_root / "sessions" / "other.md").write_text(
            "Acme Co other session notes.\n", encoding="utf-8"
        )
        a = _block(entity="Acme Co", checkbox="[x]", answer="first answer")
        b = _block(
            entity="Acme Co",
            source="sessions/other.md",
            checkbox="[x]",
            answer="second answer",
            question="Second distinct question?",
        )
        pending_path.write_text("# Pending Questions\n\n" + a + "\n---\n\n" + b)
        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 2
        assert len(list((raw_root / "answers").glob("*.md"))) == 2


# ---------------------------------------------------------------------------
# MCP helper surface
# ---------------------------------------------------------------------------


class TestListUnanswered:
    def test_returns_unanswered_only(self, pending_path: Path) -> None:
        content = (
            "# Pending Questions\n\n"
            + _block(entity="Open One")
            + "\n---\n\n"
            + _block(entity="Closed One", checkbox="[x]", answer="answer")
        )
        pending_path.write_text(content)
        items = list_unanswered(pending_path)
        assert len(items) == 1
        assert items[0]["entity"] == "Open One"
        assert "id" in items[0]
        assert "question" in items[0]

    def test_empty_when_file_missing(self, pending_path: Path) -> None:
        assert list_unanswered(pending_path) == []


class TestResolveById:
    def test_happy_path_flips_checkbox_and_inserts_answer(
        self, pending_path: Path
    ) -> None:
        pending_path.write_text("# Pending Questions\n\n" + _block())
        items = list_unanswered(pending_path)
        assert len(items) == 1
        qid = items[0]["id"]

        result = resolve_by_id(pending_path, qid, "They closed Series B in March 2026.")
        assert result["ok"] is True
        assert "[x]" in result["resolved_block"]
        assert "Series B" in result["resolved_block"]
        # athenaeum#2460: the legacy block/error aliases are gone.
        assert "block" not in result
        assert "error" not in result

        # File on disk now has the flipped checkbox + answer.
        text = pending_path.read_text()
        assert "- [x]" in text
        assert "Series B in March 2026" in text
        # Block is still in the primary file — archival happens on ingest.
        assert "Acme Corp" in text

    def test_not_found_returns_error(self, pending_path: Path) -> None:
        pending_path.write_text("# Pending Questions\n\n" + _block())
        result = resolve_by_id(pending_path, "doesnotexist", "answer")
        assert result["ok"] is False
        assert result["error_code"] == "id_not_found"
        assert "not found" in result["message"]

    def test_missing_file_returns_error(self, pending_path: Path) -> None:
        result = resolve_by_id(pending_path, "anyid", "answer")
        assert result["ok"] is False
        assert result["error_code"] == "file_missing"
        assert "not found" in result["message"]

    def test_already_answered_returns_error(self, pending_path: Path) -> None:
        pending_path.write_text("# Pending Questions\n\n" + _block())
        items = list_unanswered(pending_path)
        qid = items[0]["id"]
        assert resolve_by_id(pending_path, qid, "first")["ok"] is True
        # Second call on the same id: checkbox already [x]. Because the id
        # hash is over header + question text only (not checkbox state),
        # the id is stable across the `[ ]` -> `[x]` flip and the error
        # path we want is `already_answered` — this positively asserts the
        # id invariant documented on `_make_id`.
        result = resolve_by_id(pending_path, qid, "second")
        assert result["ok"] is False
        assert result["error_code"] == "already_answered"
        assert "already answered" in result["message"]


# ---------------------------------------------------------------------------
# Smoke: PendingQuestion dataclass round-trip
# ---------------------------------------------------------------------------


def test_tier4_render_round_trips_through_parser(tmp_path: Path) -> None:
    """End-to-end: tier4_escalate output is parseable by parse_pending_questions.

    Highest-risk regression in issue athenaeum#61 — mismatched regex between the
    renderer in `tiers.py` and the parser here. This test fails loudly
    the moment either side drifts.
    """
    from athenaeum.models import EscalationItem
    from athenaeum.tiers import tier4_escalate

    pending = tmp_path / "wiki" / "_pending_questions.md"
    pending.parent.mkdir(exist_ok=True)
    items = [
        EscalationItem(
            raw_ref="sessions/20240406T120000Z-aabb.md",
            entity_name="Acme Corp",
            conflict_type="principled",
            description="Prior wiki says Series A; new raw implies Series B.",
        ),
    ]
    tier4_escalate(items, pending, store=queue_store(pending))

    parsed = parse_pending_questions(pending)
    assert len(parsed) == 1
    pq = parsed[0]
    assert pq.entity == "Acme Corp"
    assert pq.source == "sessions/20240406T120000Z-aabb.md"
    assert pq.conflict_type == "principled"
    assert pq.answered is False
    assert pq.question  # non-empty


@pytest.mark.parametrize(
    ("entity_name", "raw_ref"),
    [
        ("Acme Corp", "sessions/foo.md"),  # clean baseline
        ('Acme "The Great" Corp', "sessions/foo.md"),  # embedded quotes
        ("Acme Corp", "sessions/foo (v2).md"),  # parens in ref
        ('Acme "The Great" Corp', "sessions/foo (v2).md"),  # both
        ('Université "Étoile" Inc', "sessions/straße.md"),  # unicode entity + ref
        ("Globex", "sessions/notes (rev 3) (final).md"),  # multiple parens in ref
    ],
)
def test_tier4_round_trip_hostile_inputs(
    tmp_path: Path, entity_name: str, raw_ref: str
) -> None:
    """tier4_escalate output must round-trip through parse_pending_questions
    cleanly even when entity_name contains double quotes and raw_ref contains
    parentheses. Guards the renderer/parser contract documented in athenaeum#61.
    """
    from athenaeum.models import EscalationItem
    from athenaeum.tiers import tier4_escalate

    pending = tmp_path / "wiki" / "_pending_questions.md"
    pending.parent.mkdir(exist_ok=True)
    items = [
        EscalationItem(
            raw_ref=raw_ref,
            entity_name=entity_name,
            conflict_type="principled",
            description="Conflict description; contract test.",
        ),
    ]
    tier4_escalate(items, pending, store=queue_store(pending))

    # Raw file frontmatter sanity: header uses the escaped form for quotes
    # but the raw ref is written unmolested.
    raw_text = pending.read_text(encoding="utf-8")
    assert raw_ref in raw_text  # paths stored verbatim

    parsed = parse_pending_questions(pending)
    assert len(parsed) == 1, f"expected 1 block, got {len(parsed)}"
    pq = parsed[0]
    assert pq.entity == entity_name  # round-trips after unescape
    assert pq.source == raw_ref  # paths preserved


# ---------------------------------------------------------------------------
# Issue athenaeum#197: source write-back — ratified verdicts edit the SOURCE memory file
# ---------------------------------------------------------------------------


def _source_block(
    *,
    entity: str = "Acme Corp",
    source: str,
    answer: str,
    also_affects: str = "",
    passage: str = "Acme is Series A as of 2024.",
    checkbox: str = "[x]",
) -> str:
    description = f"Wiki says Series A; new raw implies Series B.\nPassage A: {passage}"
    block = (
        f'## [2026-04-20] Entity: "{entity}" (from {source})\n'
        f"- {checkbox} Is Acme still Series A?\n"
        f"**Conflict type**: principled\n"
        f"**Description**: {description}\n"
    )
    if also_affects:
        block += f"**Also affects**: {also_affects}\n"
    block += f"\n{answer}\n"
    return block


def _names_page(block: str, ref: str) -> str:
    """*block* naming the page it is about, so a missing page holds it (athenaeum#4242)."""
    return block.replace("**Conflict type**", f"**Compiled page**: {ref}\n**Conflict type**", 1)


def _write_source(path: Path, body: str, *, name: str = "Acme Corp") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        "type: reference\n"
        f"name: {name}\n"
        "source: user:session-2026-04-10\n"
        "---\n\n" + body,
        encoding="utf-8",
    )


def _two_member_block(
    *,
    a_rel: str,
    b_rel: str,
    answer: str,
    entity: str = "Acme Corp",
) -> str:
    """Pending block naming two source members in resolver a/b order.

    ``**Member paths**: a, b`` carries the source paths the verdict applies
    to; ``member_paths[0]`` is side a, ``member_paths[1]`` is side b — the
    same order develop's ``enact_resolution`` expects.
    """
    return (
        f'## [2026-04-20] Entity: "{entity}" (from {a_rel})\n'
        f"- [x] Which Acme series is current?\n"
        f"**Conflict type**: principled\n"
        f"**Member paths**: {a_rel}, {b_rel}\n"
        f"**Description**: Wiki says Series A; new raw implies Series B.\n"
        f"\n{answer}\n"
    )


class TestWritebackHold:
    """Issue athenaeum#1804 — a detector-raised block whose authorized write-back
    cannot happen (non-empty answer, zero resolved source refs) is HELD
    instead of silently archived. Field-correction / schema-amendment /
    agent-raised / empty-answer blocks keep archiving unconditionally.
    """

    def test_held_block_stays_pending_and_out_of_archive(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        """AC1: a plain free-text answer whose source never resolves stays
        in the primary file, is absent from the archive, and gains exactly
        one ``**Write-back**: held`` line naming the unresolved ref."""
        block = _block(
            source="sessions/never-resolves.md",
            checkbox="[x]",
            answer="They closed Series B in March 2026.",
        )
        block = _names_page(block, "sessions/never-resolves.md")
        pending_path.write_text("# Pending Questions\n\n" + block)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 0

        primary_text = pending_path.read_text()
        assert "Acme Corp" in primary_text
        assert primary_text.count("**Write-back**: held") == 1
        assert "sessions/never-resolves.md" in primary_text

        archive_path = pending_path.parent / "_pending_questions_archive.md"
        assert not archive_path.exists()

        # Provenance IS written on the first run (the audit trail).
        assert len(list((raw_root / "answers").glob("*.md"))) == 1

    def test_held_block_resolves_on_source_restore(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        """AC3: once the missing source file is restored, the next run
        performs the write-back and archives — with no second provenance
        file."""
        src_rel = "auto-memory/scope/reference_acme.md"
        block = _source_block(source=src_rel, answer="correct_a\nSeries B is right.")
        block = _names_page(block, "auto-memory/scope/reference_acme.md")
        pending_path.write_text("# Pending Questions\n\n" + block)

        first = ingest_answers(pending_path, _raw_store(raw_root))
        assert first == 0
        assert len(list((raw_root / "answers").glob("*.md"))) == 1
        assert "**Write-back**: held" in pending_path.read_text()
        assert not (pending_path.parent / "_pending_questions_archive.md").exists()

        # Restore the source and re-run.
        src = raw_root / src_rel
        _write_source(src, "Acme is Series A as of 2024.\n")
        second = ingest_answers(pending_path, _raw_store(raw_root))
        assert second == 1

        assert "Acme Corp" not in pending_path.read_text()
        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "Acme Corp" in archive_text
        # No second provenance file.
        assert len(list((raw_root / "answers").glob("*.md"))) == 1

    def test_held_to_waived_archives_without_writeback(
        self, pending_path: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC4: a human editing ``held`` to ``waived`` on the stamp line
        archives the block on the next run WITHOUT ever calling
        ``_writeback_source``."""
        block = _block(
            source="sessions/never-resolves.md",
            checkbox="[x]",
            answer="They closed Series B in March 2026.",
        )
        block = _names_page(block, "sessions/never-resolves.md")
        pending_path.write_text("# Pending Questions\n\n" + block)

        first = ingest_answers(pending_path, _raw_store(raw_root))
        assert first == 0

        waived_text = pending_path.read_text().replace(
            "**Write-back**: held", "**Write-back**: waived", 1
        )
        pending_path.write_text(waived_text)

        import athenaeum.answers as answers_mod

        def _must_not_be_called(*_args: object, **_kwargs: object) -> int:
            raise AssertionError("_writeback_source must not be called for a waived block")

        monkeypatch.setattr(answers_mod, "_writeback_source", _must_not_be_called)

        second = ingest_answers(pending_path, _raw_store(raw_root))
        assert second == 1
        assert "Acme Corp" not in pending_path.read_text()
        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "**Write-back**: waived" in archive_text
        # No second provenance file — it was written on the first (held) run.
        assert len(list((raw_root / "answers").glob("*.md"))) == 1

    def test_run_with_only_new_hold_still_rewrites_primary_file(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        """AC5: a run whose only change is a newly-held block still
        rewrites ``_pending_questions.md`` (the old early-return skipped
        this when ``ingested == 0``)."""
        block = _block(
            source="sessions/never-resolves.md",
            checkbox="[x]",
            answer="They closed Series B in March 2026.",
        )
        block = _names_page(block, "sessions/never-resolves.md")
        original = "# Pending Questions\n\n" + block
        pending_path.write_text(original)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 0
        # The file WAS rewritten — it now carries the held stamp, so it is
        # provably not still the original bytes.
        assert pending_path.read_text() != original
        assert "**Write-back**: held" in pending_path.read_text()

    def test_field_correction_unparseable_block_holds_never_writes_back(
        self, pending_path: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Issue athenaeum#1850: a field-correction block whose description
        carries none of the ``Target:``/``Field:``/``Op:``/``Value:``/
        ``Correction ID:`` lines the escalation renderer emits cannot be
        acted on (:func:`athenaeum.corrections.parse_escalated_correction`
        fails) — it is HELD, exactly like an ordinary detector-raised block
        whose source never resolves, and its ratified apply never calls
        ``_writeback_source`` (asserted by patching it)."""
        import athenaeum.answers as answers_mod

        def _must_not_be_called(*_args: object, **_kwargs: object) -> int:
            raise AssertionError(
                "_writeback_source must not be called for a field-correction block"
            )

        monkeypatch.setattr(answers_mod, "_writeback_source", _must_not_be_called)

        block = (
            '## [2026-06-01] Entity: "Correction Co" (from raw/corrections/batch.jsonl)\n'
            "- [x] Ratify the proposed field correction?\n"
            "**Conflict type**: field-correction\n"
            "**Description**: Proposed correction to the `founded` field.\n"
            "\n"
            "ratify\n"
        )
        original = "# Pending Questions\n\n" + block
        pending_path.write_text(original)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 0
        assert "Correction Co" in pending_path.read_text()
        assert "**Write-back**: held" in pending_path.read_text()
        assert not (pending_path.parent / "_pending_questions_archive.md").exists()

        # Second run: nothing changed, byte-identical, no second stamp line.
        held_text = pending_path.read_text()
        count2 = ingest_answers(pending_path, _raw_store(raw_root))
        assert count2 == 0
        assert pending_path.read_text() == held_text
        assert held_text.count("**Write-back**:") == 1

    def test_schema_amendment_never_writes_back_and_archive_is_stamped(
        self, pending_path: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC6, schema-amendment sibling of the field-correction case above."""
        import athenaeum.answers as answers_mod

        def _must_not_be_called(*_args: object, **_kwargs: object) -> int:
            raise AssertionError(
                "_writeback_source must not be called for a schema-amendment block"
            )

        monkeypatch.setattr(answers_mod, "_writeback_source", _must_not_be_called)

        block = (
            '## [2026-06-01] Entity: "Schema Co" (from raw/corrections/batch2.jsonl)\n'
            "- [x] Ratify the proposed schema amendment?\n"
            "**Conflict type**: schema-amendment\n"
            "**Description**: Proposed a new `founded_quarter` field.\n"
            "\n"
            "ratify\n"
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1

        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "**Write-back**: none" in archive_text
        assert "schema-amendment" in archive_text

    def test_agent_raised_block_archives_even_with_unresolvable_source(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        """AC7 (agent-raised half): an answered agent-raised block archives
        exactly as today, even though its source never resolves."""
        from athenaeum.answers import raise_pending_question

        raise_pending_question(
            pending_path,
            "Is Krobar still the primary venture?",
            "Raised while reviewing the roadmap.",
            entity="Tristan",
        )
        text = pending_path.read_text().replace("- [ ]", "- [x]", 1)
        text += "\nNo, they are co-equal now.\n"
        pending_path.write_text(text)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1
        assert "**Write-back**: held" not in (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "Tristan" not in pending_path.read_text()

    def test_empty_answer_body_archives_without_holding(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        """AC7 (empty-answer half): a detector-raised block answered with an
        empty body archives exactly as today — nothing was authorized, so
        there is nothing to hold."""
        block = _block(source="sessions/never-resolves.md", checkbox="[x]")
        pending_path.write_text("# Pending Questions\n\n" + block)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1
        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "**Write-back**: held" not in archive_text
        assert "**Write-back**: none" not in archive_text

    def test_writeback_status_line_excluded_from_answer_body(self) -> None:
        """AC8: the ``**Write-back**:`` stamp line must never reach the
        answer body ``_writeback_source`` builds (so it can't masquerade as
        part of the verdict or as free text for the proposer)."""
        from athenaeum.answers import _answer_body

        pq = PendingQuestion(
            id="q1",
            entity="Acme Corp",
            source="sessions/x.md",
            question="Which series?",
            conflict_type="principled",
            description="desc",
            created_at="2026-04-20",
            answered=True,
            answer_lines=[
                "correct_a",
                "Series A is right.",
                "**Write-back**: held — no source ref resolved (sessions/x.md) "
                "as of 2026-04-20T00:00:00Z; restore the source or change "
                '"held" to "waived" to archive without a write',
            ],
            raw_block="unused",
        )
        body = _answer_body(pq)
        assert "Write-back" not in body
        assert "correct_a" in body
        assert "Series A is right." in body

    def test_report_accumulator_counts(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        """The optional ``report`` accumulator receives files written, held
        count, waived count, and archived-with-no-write-back counts by
        class — without changing the plain ``int`` return value.

        Issue athenaeum#1850: the ``field-correction`` fixture below carries
        no ``Target:``/``Field:``/... lines, so its ratified-apply parse
        fails and it now HOLDS (moved off the ``archived_no_writeback``
        path, which is ``schema-amendment``-only now — see the sibling
        schema-amendment test for that stamp)."""
        from athenaeum.answers import IngestAnswersReport

        held_block = _block(
            entity="Held Co",
            source="sessions/never-resolves.md",
            checkbox="[x]",
            answer="Non-empty answer.",
        )
        correction_block = (
            '## [2026-06-01] Entity: "Correction Co" (from raw/corrections/batch.jsonl)\n'
            "- [x] Ratify?\n"
            "**Conflict type**: field-correction\n"
            "**Description**: field correction.\n"
            "\nratify\n"
        )
        held_block = _names_page(held_block, "sessions/never-resolves.md")
        pending_path.write_text(
            "# Pending Questions\n\n" + held_block + "\n---\n\n" + correction_block
        )

        report = IngestAnswersReport()
        count = ingest_answers(pending_path, _raw_store(raw_root), report=report)

        assert count == 0  # both blocks held, nothing archived
        assert report.held == 2
        assert report.archived_no_writeback == {}
        assert report.corrections_applied == 0
        assert report.corrections_rejected == 0


class TestFieldCorrectionApply:
    """Issue athenaeum#1850: ``ingest-answers`` applies an operator-ratified
    field correction to its target page by re-driving
    :func:`athenaeum.corrections.process_correction_record` in ratified
    mode, rather than the permanent-hold stamp this class used to carry."""

    @staticmethod
    def _write_page(wiki: Path, filename: str, meta: dict) -> Path:
        wiki.mkdir(parents=True, exist_ok=True)
        page = wiki / filename
        lines = ["---"]
        for k, v in meta.items():
            if isinstance(v, list):
                lines.append(f"{k}:")
                for item in v:
                    lines.append(f"  - {item}")
            else:
                lines.append(f"{k}: {v}")
        lines.append("---")
        page.write_text(
            "\n".join(lines) + f"\n\n# {meta.get('name')}\n\nBody.\n", encoding="utf-8"
        )
        return page

    @staticmethod
    def _correction_block(
        *,
        entity: str,
        target: dict,
        op: str,
        field: str,
        value: object,
        raw_ref: str = "raw/corrections/batch.jsonl",
        date: str = "2026-06-01",
        source: str = "api:enrichment-vendor",
        reason: str = "equal rank, undated — reasoning must settle it",
        checkbox: str = "[ ]",
        answer: str = "",
        schema_version: int = 1,
    ) -> tuple[str, str]:
        """Build a synthetic escalation block matching
        ``librarian._run_correction_phase._escalate_one``'s renderer.
        Returns ``(block_text, correction_id)``."""
        from athenaeum.corrections import (
            compute_correction_id,
            render_correction_id_marker,
        )

        cid = compute_correction_id(
            schema_version=schema_version,
            target=target,
            op=op,
            field_name=field,
            value=value,
        )
        description_lines = [
            f"Target: {json.dumps(target, sort_keys=True)}",
            f"Field: {field}",
            f"Op: {op}",
            f"Value: {value!r}",
            f"Source: {source}",
            f"Reason: {reason}",
            render_correction_id_marker(cid),
        ]
        description = "\n".join(description_lines)
        block = (
            f'## [{date}] Entity: "{entity}" (from {raw_ref})\n'
            f"- {checkbox} Ratify the proposed field correction?\n"
            "**Conflict type**: field-correction\n"
            f"**Description**: {description}\n"
        )
        if answer:
            block += f"\n{answer}\n"
        return block, cid

    @staticmethod
    def _page_meta(path: Path) -> dict:
        from athenaeum.models import parse_frontmatter

        meta, _ = parse_frontmatter(path.read_text(encoding="utf-8"))
        return meta

    def test_ratify_applies_scalar_set(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        wiki = pending_path.parent
        page = self._write_page(
            wiki,
            "person-a.md",
            {"uid": "person-a", "type": "person", "name": "A", "current_title": "CTO"},
        )
        target = {"uid": "person-a"}
        block, cid = self._correction_block(
            entity="A",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        [pq] = parse_pending_questions(pending_path)

        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        count = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count == 1

        meta = self._page_meta(page)
        assert meta["current_title"] == "VP Engineering"
        assert meta["field_sources"]["current_title"] == f"user:pending-question:{pq.id}"

        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "**Write-back**: applied" in archive_text
        assert cid in archive_text

    def test_ratify_applies_list_add_without_calling_decide_verdict(
        self, pending_path: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.corrections as corrections_mod

        def _must_not_be_called(**_kwargs: object) -> None:
            raise AssertionError("decide_verdict must not be called in ratified mode")

        monkeypatch.setattr(corrections_mod, "decide_verdict", _must_not_be_called)

        wiki = pending_path.parent
        page = self._write_page(
            wiki,
            "person-b.md",
            {"uid": "person-b", "type": "person", "name": "B", "tags": ["alpha"]},
        )
        target = {"uid": "person-b"}
        block, _cid = self._correction_block(
            entity="B",
            target=target,
            op="add",
            field="tags",
            value="beta",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        config = {
            "librarian": {
                "corrections": {"fields": {"tags": {"shape": "list", "writers": []}}}
            }
        }
        count = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count == 1

        meta = self._page_meta(page)
        assert meta["tags"] == ["alpha", "beta"]

    def test_ratify_applies_list_remove_without_calling_decide_verdict(
        self, pending_path: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.corrections as corrections_mod

        def _must_not_be_called(**_kwargs: object) -> None:
            raise AssertionError("decide_verdict must not be called in ratified mode")

        monkeypatch.setattr(corrections_mod, "decide_verdict", _must_not_be_called)

        wiki = pending_path.parent
        page = self._write_page(
            wiki,
            "person-c.md",
            {
                "uid": "person-c",
                "type": "person",
                "name": "C",
                "tags": ["alpha", "beta"],
                "field_sources": {"tags": [{"value": "beta", "source": "api:apollo"}]},
            },
        )
        target = {"uid": "person-c"}
        block, _cid = self._correction_block(
            entity="C",
            target=target,
            op="remove",
            field="tags",
            value="beta",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        config = {
            "librarian": {
                "corrections": {"fields": {"tags": {"shape": "list", "writers": []}}}
            }
        }
        count = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count == 1

        meta = self._page_meta(page)
        assert meta["tags"] == ["alpha"]

    def test_reject_archives_with_no_write(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        wiki = pending_path.parent
        page = self._write_page(
            wiki,
            "person-d.md",
            {"uid": "person-d", "type": "person", "name": "D", "current_title": "CTO"},
        )
        before = page.read_text()
        target = {"uid": "person-d"}
        block, cid = self._correction_block(
            entity="D",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="reject",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        count = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count == 1
        assert page.read_text() == before

        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "**Write-back**: rejected" in archive_text
        assert cid in archive_text

    def test_held_unrecognized_answer_token(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        wiki = pending_path.parent
        self._write_page(
            wiki, "person-e.md", {"uid": "person-e", "type": "person", "name": "E"}
        )
        target = {"uid": "person-e"}
        block, _cid = self._correction_block(
            entity="E",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="maybe",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        count = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count == 0
        assert "**Write-back**: held" in pending_path.read_text()
        assert not (
            pending_path.parent / "_pending_questions_archive.md"
        ).exists()

    def test_held_empty_answer_body(self, pending_path: Path, raw_root: Path) -> None:
        wiki = pending_path.parent
        self._write_page(
            wiki, "person-e2.md", {"uid": "person-e2", "type": "person", "name": "E2"}
        )
        target = {"uid": "person-e2"}
        block, _cid = self._correction_block(
            entity="E2",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        count = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count == 0
        assert "**Write-back**: held" in pending_path.read_text()
        assert not (
            pending_path.parent / "_pending_questions_archive.md"
        ).exists()

    def test_held_block_missing_lines(self, pending_path: Path, raw_root: Path) -> None:
        block = (
            '## [2026-06-01] Entity: "F" (from raw/corrections/batch.jsonl)\n'
            "- [x] Ratify the proposed field correction?\n"
            "**Conflict type**: field-correction\n"
            "**Description**: Target: {\"uid\": \"person-f\"}\nField: current_title\n"
            "\nratify\n"
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 0
        assert "**Write-back**: held" in pending_path.read_text()

    def test_held_bad_value_literal(self, pending_path: Path, raw_root: Path) -> None:
        wiki = pending_path.parent
        self._write_page(
            wiki, "person-g.md", {"uid": "person-g", "type": "person", "name": "G"}
        )
        target = {"uid": "person-g"}
        block, cid = self._correction_block(
            entity="G",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        # Corrupt the rendered Value: line into something ast.literal_eval rejects,
        # while leaving the (now-mismatched) Correction ID line untouched —
        # this also exercises the id-mismatch branch, since the corrupted
        # value no longer hashes to cid.
        block = block.replace("Value: 'VP Engineering'", "Value: not(a(literal", 1)
        pending_path.write_text("# Pending Questions\n\n" + block)
        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 0
        assert "**Write-back**: held" in pending_path.read_text()

    def test_held_correction_id_mismatch(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        wiki = pending_path.parent
        self._write_page(
            wiki, "person-h.md", {"uid": "person-h", "type": "person", "name": "H"}
        )
        target = {"uid": "person-h"}
        block, cid = self._correction_block(
            entity="H",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        block = block.replace(cid, "0" * 16, 1)
        pending_path.write_text("# Pending Questions\n\n" + block)
        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 0
        assert "**Write-back**: held" in pending_path.read_text()

    def test_held_target_does_not_resolve(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        # A handle-shaped target with zero registry/index matches resolves
        # to "creatable" for an ORDINARY correction (issue athenaeum#865) —
        # ratified mode must reject it instead (design doc §6.4: a ratified
        # correction never creates an entity), which is the "target no
        # longer resolves to an existing page" AC case.
        target = {"handle": {"apollo_organization_id": "org-nope"}, "type": "organization"}
        block, _cid = self._correction_block(
            entity="Nope",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        count = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count == 0
        held_text = pending_path.read_text()
        assert "**Write-back**: held" in held_text
        assert "no longer resolves to an existing page" in held_text

    def test_held_field_not_on_allowlist(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        wiki = pending_path.parent
        self._write_page(
            wiki, "person-i.md", {"uid": "person-i", "type": "person", "name": "I"}
        )
        target = {"uid": "person-i"}
        block, _cid = self._correction_block(
            entity="I",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        # No config at all -> resolve_corrections_fields({}) is empty ->
        # "current_title" is not on the allowlist.
        count = ingest_answers(pending_path, _raw_store(raw_root), config={})
        assert count == 0
        assert "**Write-back**: held" in pending_path.read_text()

    def test_held_second_run_byte_identical_no_duplicate_stamp(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        target = {"uid": "person-nope"}
        block, _cid = self._correction_block(
            entity="Nope",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        ingest_answers(pending_path, _raw_store(raw_root), config=config)
        held_text = pending_path.read_text()
        assert held_text.count("**Write-back**:") == 1

        count2 = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count2 == 0
        assert pending_path.read_text() == held_text

    def test_held_resolves_on_later_run_when_target_page_restored(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        wiki = pending_path.parent
        target = {"uid": "person-j"}
        block, _cid = self._correction_block(
            entity="J",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        count1 = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count1 == 0
        assert "**Write-back**: held" in pending_path.read_text()

        # The blocker clears: the target page shows up.
        page = self._write_page(
            wiki, "person-j.md", {"uid": "person-j", "type": "person", "name": "J"}
        )
        count2 = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count2 == 1
        assert "**Write-back**: held" not in pending_path.read_text()

        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "**Write-back**: applied" in archive_text
        meta = self._page_meta(page)
        assert meta["current_title"] == "VP Engineering"

    def test_held_edit_to_reject_archives_with_no_write(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        wiki = pending_path.parent
        page = self._write_page(
            wiki, "person-k.md", {"uid": "person-k", "type": "person", "name": "K"}
        )
        before = page.read_text()
        target = {"uid": "person-k"}
        block, _cid = self._correction_block(
            entity="K",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="maybe",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert "**Write-back**: held" in pending_path.read_text()

        edited = pending_path.read_text().replace("maybe", "reject", 1)
        pending_path.write_text(edited)
        count2 = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count2 == 1
        assert page.read_text() == before

        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "**Write-back**: rejected" in archive_text

    def test_held_edit_waived_archives_without_write(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        target = {"uid": "person-nope-2"}
        block, _cid = self._correction_block(
            entity="Nope2",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        ingest_answers(pending_path, _raw_store(raw_root), config=config)
        waived_text = pending_path.read_text().replace(
            "**Write-back**: held", "**Write-back**: waived", 1
        )
        pending_path.write_text(waived_text)

        count2 = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count2 == 1
        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "**Write-back**: waived" in archive_text

    def test_second_ratify_is_noop(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        wiki = pending_path.parent
        page = self._write_page(
            wiki,
            "person-l.md",
            {"uid": "person-l", "type": "person", "name": "L", "current_title": "CTO"},
        )
        target = {"uid": "person-l"}
        block, _cid = self._correction_block(
            entity="L",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        ingest_answers(pending_path, _raw_store(raw_root), config=config)
        page_after_first = page.read_text()

        # A second, separately-answered block proposing the SAME already-
        # applied value.
        block2, _cid2 = self._correction_block(
            entity="L",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
            raw_ref="raw/corrections/batch2.jsonl",
        )
        pending_path.write_text("# Pending Questions\n\n" + block2)
        count2 = ingest_answers(pending_path, _raw_store(raw_root), config=config)
        assert count2 == 1
        assert page.read_text() == page_after_first

        archive_text = (
            pending_path.parent / "_pending_questions_archive.md"
        ).read_text()
        assert "**Write-back**: applied — noop" in archive_text

    def test_never_calls_writeback_source_or_freetext_proposer(
        self,
        pending_path: Path,
        raw_root: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import athenaeum.answers as answers_mod
        import athenaeum.resolutions as resolutions_mod

        def _must_not_be_called(*_args: object, **_kwargs: object) -> int:
            raise AssertionError("must not be called for a field-correction block")

        monkeypatch.setattr(answers_mod, "_writeback_source", _must_not_be_called)
        monkeypatch.setattr(
            resolutions_mod, "propose_freetext_source_edits", _must_not_be_called
        )

        class _RaisingMessages:
            def create(self, *_args: object, **_kwargs: object) -> object:
                raise AssertionError("must never reach the LLM client")

        class _FakeClient:
            messages = _RaisingMessages()

        wiki = pending_path.parent
        self._write_page(
            wiki,
            "person-m.md",
            {"uid": "person-m", "type": "person", "name": "M", "current_title": "CTO"},
        )
        target = {"uid": "person-m"}
        block, _cid = self._correction_block(
            entity="M",
            target=target,
            op="set",
            field="current_title",
            value="VP Engineering",
            checkbox="[x]",
            answer="ratify",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"current_title": {"shape": "scalar", "writers": []}}
                }
            }
        }
        count = ingest_answers(
            pending_path, _raw_store(raw_root), client=_FakeClient(), config=config
        )
        assert count == 1


class TestSourceWriteBack:
    def test_correct_deletes_wrong_member_file(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        # develop's contract: correct_a means side a is correct → DELETE the
        # WRONG member (side b = member_paths[1]). The wiki regenerates clean
        # from the surviving member; no in-place passage rewrite.
        a_rel = "auto-memory/scope/reference_acme_a.md"
        b_rel = "auto-memory/scope/reference_acme_b.md"
        a = raw_root / a_rel
        b = raw_root / b_rel
        _write_source(a, "Acme is Series A as of 2024.\n")
        _write_source(b, "Acme is Series B.\n", name="Acme B")

        block = _two_member_block(
            a_rel=a_rel,
            b_rel=b_rel,
            answer="correct_a\nSide a is right.",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1

        # Winner (a) survives; wrong member (b) deleted.
        assert a.exists()
        assert not b.exists()

        # Provenance doc STILL written.
        answer_files = list((raw_root / "answers").glob("*.md"))
        assert len(answer_files) == 1

    def test_keep_marks_loser_superseded(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        # keep_a: a wins, the LOSING member (b) is marked superseded_by the
        # winner's name. Non-destructive — both files kept.
        a_rel = "auto-memory/scope/reference_acme_a.md"
        b_rel = "auto-memory/scope/reference_acme_b.md"
        a = raw_root / a_rel
        b = raw_root / b_rel
        _write_source(a, "Acme is Series A.\n", name="Acme Corp")
        _write_source(b, "Acme is Series B.\n", name="Acme B")

        block = _two_member_block(
            a_rel=a_rel, b_rel=b_rel, answer="keep_a\nKeep the A snapshot."
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        assert ingest_answers(pending_path, _raw_store(raw_root)) == 1

        # Both files kept; loser b marked superseded_by the winner name.
        assert a.exists()
        assert b.exists()
        assert "superseded_by: Acme Corp" in b.read_text()

    def test_deprecate_both_marks_both_members(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        a_rel = "auto-memory/scope/reference_acme_a.md"
        b_rel = "auto-memory/scope/reference_acme_b.md"
        a = raw_root / a_rel
        b = raw_root / b_rel
        _write_source(a, "Acme is Series A.\n")
        _write_source(b, "Acme is Series B.\n", name="Acme B")

        block = _two_member_block(
            a_rel=a_rel, b_rel=b_rel, answer="deprecate_both\nBoth stale."
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        assert ingest_answers(pending_path, _raw_store(raw_root)) == 1
        assert "deprecated: true" in a.read_text()
        assert "deprecated: true" in b.read_text()

    def test_archive_marks_single_source_deprecated(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        # A human "archive/mark historical" verdict on a single named source
        # reuses the deprecated:true frontmatter marker — no new editor.
        src_rel = "auto-memory/scope/reference_acme.md"
        src = raw_root / src_rel
        _write_source(src, "Acme is Series A as of 2024.\n")

        block = _source_block(source=src_rel, answer="archive\nNo longer relevant.")
        pending_path.write_text("# Pending Questions\n\n" + block)

        assert ingest_answers(pending_path, _raw_store(raw_root)) == 1
        src_text = src.read_text()
        assert "deprecated: true" in src_text
        # Body content preserved (non-destructive whole-file marker).
        assert "Acme is Series A as of 2024." in src_text

    def test_retain_both_annotates_source_non_destructively(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        src_rel = "auto-memory/scope/reference_acme.md"
        src = raw_root / src_rel
        _write_source(src, "Acme is Series A as of 2024.\n")

        block = _source_block(
            source=src_rel,
            answer=(
                "retain_both_with_context\n"
                "Series A is the 2024 snapshot; Series B is 2026. Both valid."
            ),
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1

        src_text = src.read_text()
        # Original passage NOT deleted.
        assert "Acme is Series A as of 2024." in src_text
        # Annotation recorded.
        assert "2024 snapshot" in src_text

        # Provenance still emitted.
        assert len(list((raw_root / "answers").glob("*.md"))) == 1

    def test_free_text_answer_without_token_annotated_not_dropped(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        src_rel = "auto-memory/scope/reference_acme.md"
        src = raw_root / src_rel
        _write_source(src, "Acme is Series A as of 2024.\n")

        block = _source_block(
            source=src_rel,
            answer="Honestly I'm not sure but lean towards keeping it for now.",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 1

        src_text = src.read_text()
        # Free-text recorded as an authoritative annotation — never dropped.
        assert "lean towards keeping it" in src_text
        # Non-destructive: original passage preserved.
        assert "Acme is Series A as of 2024." in src_text

    def test_source_missing_holds_instead_of_archiving(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        # Issue athenaeum#1804: the source file does not exist on disk and the
        # answer is non-empty (a real authorized write-back) — the block must
        # be HELD, not silently archived with the write dropped. Provenance
        # is still written (the audit trail), but the block stays in the
        # primary file with a `**Write-back**: held` line.
        block = _source_block(
            source="auto-memory/scope/gone.md",
            answer="correct_a\nNew value.",
        )
        block = _names_page(block, "auto-memory/scope/gone.md")
        pending_path.write_text("# Pending Questions\n\n" + block)

        count = ingest_answers(pending_path, _raw_store(raw_root))
        assert count == 0
        assert len(list((raw_root / "answers").glob("*.md"))) == 1

        primary_text = pending_path.read_text()
        assert "Acme Corp" in primary_text
        assert "**Write-back**: held" in primary_text
        assert "auto-memory/scope/gone.md" in primary_text

        archive_path = pending_path.parent / "_pending_questions_archive.md"
        assert not archive_path.exists()

        # Second run: still unresolved — no additional provenance file, no
        # second Write-back line, primary file byte-identical.
        count2 = ingest_answers(pending_path, _raw_store(raw_root))
        assert count2 == 0
        assert len(list((raw_root / "answers").glob("*.md"))) == 1
        assert pending_path.read_text() == primary_text
        assert primary_text.count("**Write-back**:") == 1


def _freetext_proposer_client(
    new_body: str,
    *,
    path_str: str,
    input_tokens: int = 120,
    output_tokens: int = 40,
    cache_creation_input_tokens: int = 0,
    cache_read_input_tokens: int = 0,
):
    """Fake Anthropic client for the free-text source-edit proposer.

    Returns a JSON ``edits`` payload naming ``path_str`` with the supplied
    ``new_body``, and a ``.usage`` carrying real ints so
    :func:`athenaeum.models.cache_usage_counts` accumulates non-zero counts
    (a bare ``MagicMock`` would coerce to 0 via the int-guard).
    """
    import json
    from unittest.mock import MagicMock

    client = MagicMock()
    response = MagicMock()
    payload = json.dumps(
        {"edits": [{"path": path_str, "changed": True, "new_body": new_body}]}
    )
    response.content = [MagicMock(text=payload)]
    response.usage = MagicMock(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_creation_input_tokens=cache_creation_input_tokens,
        cache_read_input_tokens=cache_read_input_tokens,
    )
    client.messages.create.return_value = response
    return client


class TestIngestAnswersUsageAccounting:
    """Issue athenaeum#248: the ingest-answers free-text path is metered.

    The free-text proposer (the only LLM call on this path) accumulates its
    response's token + cache counts into a run-level ``TokenUsage`` and the
    call site counts one ``api_calls`` attempt. A one-line cost summary is
    emitted when >= 1 API call was made, and absent otherwise.
    """

    def test_freetext_proposer_accumulates_tokens_and_cache(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        """RED on current code: tokens/cache flow into the threaded usage."""
        from athenaeum.models import TokenUsage
        from athenaeum.resolutions import propose_freetext_source_edits

        src = raw_root / "auto-memory" / "scope" / "reference_acme.md"
        _write_source(src, "Acme is Series A as of 2024.\n")
        _, body = (
            src.read_text(encoding="utf-8").split("---\n\n", 1)
            if "---\n\n" in src.read_text(encoding="utf-8")
            else ("", "Acme is Series A as of 2024.\n")
        )

        client = _freetext_proposer_client(
            "Acme is Series B as of 2026.\n",
            path_str=str(src),
            input_tokens=120,
            output_tokens=40,
            cache_creation_input_tokens=15,
            cache_read_input_tokens=7,
        )
        usage = TokenUsage()
        proposed = propose_freetext_source_edits(
            "Use the 2026 figure.",
            [(src, body)],
            ["Acme is Series A as of 2024."],
            client,
            None,
            usage=usage,
        )

        assert proposed  # the proposer returned an edit
        assert usage.input_tokens == 120
        assert usage.output_tokens == 40
        assert usage.cache_creation_input_tokens == 15
        assert usage.cache_read_input_tokens == 7
        # athenaeum#239 convention: the callee never bumps api_calls (caller counts).
        assert usage.api_calls == 0

    def test_callee_does_not_bump_api_calls(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        """Mirror the athenaeum#239 convention test: the proposer counts no attempt."""
        from athenaeum.models import TokenUsage
        from athenaeum.resolutions import propose_freetext_source_edits

        src = raw_root / "auto-memory" / "scope" / "reference_acme.md"
        _write_source(src, "Acme is Series A.\n")
        client = _freetext_proposer_client("Acme is Series B.\n", path_str=str(src))
        usage = TokenUsage()
        propose_freetext_source_edits(
            "Use the newer value.",
            [(src, "Acme is Series A.\n")],
            [],
            client,
            None,
            usage=usage,
        )
        assert usage.api_calls == 0

    def test_call_without_usage_keeps_current_behavior(
        self, pending_path: Path, raw_root: Path
    ) -> None:
        """External callers omitting ``usage`` are unaffected (keyword-default)."""
        from athenaeum.resolutions import propose_freetext_source_edits

        src = raw_root / "auto-memory" / "scope" / "reference_acme.md"
        _write_source(src, "Acme is Series A.\n")
        client = _freetext_proposer_client("Acme is Series B.\n", path_str=str(src))
        # No usage kwarg — must not raise and must still return the edit.
        proposed = propose_freetext_source_edits(
            "Use the newer value.",
            [(src, "Acme is Series A.\n")],
            [],
            client,
            None,
        )
        assert proposed[src] == "Acme is Series B.\n"

    def test_ingest_run_accumulates_and_logs_summary(
        self,
        pending_path: Path,
        raw_root: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """End-to-end: a free-text ingest run meters spend and logs a summary."""
        import logging

        src_rel = "auto-memory/scope/reference_acme.md"
        src = raw_root / src_rel
        _write_source(src, "Acme is Series A as of 2024.\n")

        block = _source_block(
            source=src_rel,
            answer="Use the 2026 figure going forward.",
        )
        pending_path.write_text("# Pending Questions\n\n" + block)

        client = _freetext_proposer_client(
            "Acme is Series B as of 2026.\n",
            path_str=str(src),
            input_tokens=200,
            output_tokens=60,
            cache_creation_input_tokens=10,
            cache_read_input_tokens=5,
        )
        caplog.set_level(logging.INFO, logger="athenaeum.answers")

        count = ingest_answers(pending_path, _raw_store(raw_root), client=client)
        assert count == 1

        messages = [r.getMessage() for r in caplog.records]
        summary = [m for m in messages if m.startswith("Token usage:")]
        assert summary, messages
        line = summary[0]
        assert "1 API calls" in line
        assert "200 input + 60 output = 260 total" in line
        assert "(cache: 10 written, 5 read)" in line
        assert "estimated)" in line

    def test_no_summary_when_no_api_call(
        self,
        pending_path: Path,
        raw_root: Path,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A run that makes no API call emits no summary line."""
        import logging

        src_rel = "auto-memory/scope/reference_acme.md"
        src = raw_root / src_rel
        _write_source(src, "Acme is Series A as of 2024.\n")

        # An enacting verdict (archive) never calls the proposer; client=None
        # also guarantees no API call.
        block = _source_block(source=src_rel, answer="archive\nNo longer relevant.")
        pending_path.write_text("# Pending Questions\n\n" + block)
        caplog.set_level(logging.INFO, logger="athenaeum.answers")

        count = ingest_answers(pending_path, _raw_store(raw_root), client=None)
        assert count == 1
        messages = [r.getMessage() for r in caplog.records]
        assert not any(m.startswith("Token usage:") for m in messages), messages


def test_corrected_source_no_longer_regenerates_conflict(
    pending_path: Path, raw_root: Path, content_reader
) -> None:
    """Regression / real acceptance (issue athenaeum#197).

    Proves the fix changes the detector's verdict, not merely the cluster
    structure. A genuinely-conflicting 2-member cluster (a vs b) WOULD flag
    pre-ingest (proven with a stubbed contradiction verdict). After ingest
    enacts ``correct_a`` and write-back DELETES the wrong member (b), the
    surviving member SET — rebuilt from disk — no longer contains the
    conflicting partner, so the same stubbed detector cannot re-flag it.

    Fix-dependent: if write-back is disabled, b survives on disk, the
    rebuilt set is still ``[a, b]``, and the stub re-flags ``detected=True``
    — so this test goes red. The post-ingest assertion's outcome is driven
    by whether the wrong member was actually removed, not by a structural
    singleton/None-client short-circuit.
    """
    from unittest.mock import MagicMock

    from athenaeum.contradictions import detect_contradictions
    from athenaeum.models import AutoMemoryFile

    a_rel = "auto-memory/scope/reference_acme_a.md"
    b_rel = "auto-memory/scope/reference_acme_b.md"
    a = raw_root / a_rel
    b = raw_root / b_rel
    _write_source(a, "Acme is Series A as of 2024.\n")
    _write_source(b, "Acme is Series B as of 2026.\n", name="Acme B")

    # Stub the Anthropic client to return a contradiction verdict for the
    # a/b claim-pair. Mirrors tests/test_contradictions.py::_fake_client —
    # no network call is made.
    contradiction_payload = (
        '{"detected": true, "conflict_type": "factual", '
        '"members_involved": ["scope/reference_acme_a.md", '
        '"scope/reference_acme_b.md"], '
        '"conflicting_passages": ["Acme is Series A as of 2024.", '
        '"Acme is Series B as of 2026."], '
        '"rationale": "Series A vs Series B for the same company."}'
    )
    stub_client = MagicMock()
    stub_response = MagicMock()
    stub_response.content = [MagicMock(text=contradiction_payload)]
    stub_client.messages.create.return_value = stub_response

    def _members_on_disk() -> list[AutoMemoryFile]:
        """Rebuild the member cluster from whatever survives on disk."""
        return [
            AutoMemoryFile(
                path=p, origin_scope="scope", memory_type="reference", reader=content_reader
            )
            for p in sorted((raw_root / "auto-memory/scope").glob("*.md"))
        ]

    # PRE-ingest: the genuine 2-member cluster WOULD flag. This proves the
    # pair really conflicts and the stub really detects it — independent of
    # any write-back behavior.
    pre = detect_contradictions(_members_on_disk(), client=stub_client)
    assert pre.detected is True

    block = _two_member_block(
        a_rel=a_rel, b_rel=b_rel, answer="correct_a\nSide a is right."
    )
    pending_path.write_text("# Pending Questions\n\n" + block)

    assert ingest_answers(pending_path, _raw_store(raw_root)) == 1

    # Write-back enacted ``correct_a``: wrong member (b) deleted, a kept.
    assert a.exists()
    assert not b.exists()

    # POST-ingest: re-run the SAME stub detector over the surviving member
    # set. The conflicting partner is gone, so the cluster can no longer be
    # flagged. This is fix-dependent — with write-back disabled, b would
    # still be on disk, the set would still be [a, b], and the stub would
    # re-flag detected=True (test would fail).
    post = detect_contradictions(_members_on_disk(), client=stub_client)
    assert post.detected is False


def test_pending_question_is_dataclass() -> None:
    pq = PendingQuestion(
        id="abc",
        entity="E",
        source="s",
        question="q",
        conflict_type="ambiguous",
        description="d",
        created_at="2026-04-20",
        answered=False,
        answer_lines=[],
        raw_block="",
    )
    assert pq.id == "abc"
    assert pq.answered is False


# ---------------------------------------------------------------------------
# Q4: multi-line description capture
# ---------------------------------------------------------------------------


def test_description_captures_multiple_lines(pending_path: Path) -> None:
    """A **Description**: that spans 3+ lines should survive the parse.

    Prior implementation captured only the first line, silently dropping
    continuation text. Guards Quine Q4.
    """
    content = (
        "# Pending Questions\n\n"
        '## [2026-04-20] Entity: "Acme Corp" (from sessions/x.md)\n'
        "- [ ] Is Acme still Series A?\n"
        "**Conflict type**: principled\n"
        "**Description**: Line one of description.\n"
        "Line two continues the description.\n"
        "Line three wraps it up.\n"
    )
    pending_path.write_text(content)
    parsed = parse_pending_questions(pending_path)
    assert len(parsed) == 1
    desc = parsed[0].description
    assert "Line one of description." in desc
    assert "Line two continues the description." in desc
    assert "Line three wraps it up." in desc


# ---------------------------------------------------------------------------
# Q5: archive dedup guard
# ---------------------------------------------------------------------------


def test_archive_skips_duplicate_entry(
    pending_path: Path,
    raw_root: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """If the exact raw_block of an answered item is already in the archive,
    a second ingest must not duplicate it. Guards Quine Q5.
    """
    answered = _block(checkbox="[x]", answer="Confirmed.")
    pending_path.write_text("# Pending Questions\n\n" + answered)

    first = ingest_answers(pending_path, _raw_store(raw_root))
    assert first == 1

    archive_path = pending_path.parent / "_pending_questions_archive.md"
    after_first = archive_path.read_text(encoding="utf-8")
    first_count = after_first.count("Acme Corp")
    assert first_count == 1

    # Simulate the user re-pasting the already-answered block into the
    # primary file (for example after restoring from a backup).
    pending_path.write_text("# Pending Questions\n\n" + answered)
    second = ingest_answers(pending_path, _raw_store(raw_root))
    # The block is still "answered" so it is ingested once for the raw
    # intake step, but the archive dedup guard should catch the duplicate.
    assert second == 1

    after_second = archive_path.read_text(encoding="utf-8")
    second_count = after_second.count("Acme Corp")
    assert (
        second_count == 1
    ), f"archive must not duplicate: before={first_count}, after={second_count}"
    err = capsys.readouterr().err
    assert "skipping duplicate archive entry" in err


# ---------------------------------------------------------------------------
# Q7: id stability invariant (locked on both sides)
# ---------------------------------------------------------------------------


def test_id_stable_across_checkbox_flip(pending_path: Path) -> None:
    """Flipping ``- [ ]`` to ``- [x]`` must not change the question id.

    This is the contract that lets an agent cache the id from
    list_pending_questions and still call resolve_question against it —
    without this invariant, resolve_question would be a race with id churn.
    """
    pending_path.write_text("# Pending Questions\n\n" + _block(checkbox="[ ]"))
    id_before = parse_pending_questions(pending_path)[0].id

    pending_path.write_text("# Pending Questions\n\n" + _block(checkbox="[x]"))
    id_after = parse_pending_questions(pending_path)[0].id

    assert id_before == id_after


def test_id_changes_when_question_edited(pending_path: Path) -> None:
    """Editing the question text itself MUST produce a new id.

    The inverse of test_id_stable_across_checkbox_flip — locks the id
    invariant on both sides so a future refactor can't silently break it.
    """
    pending_path.write_text(
        "# Pending Questions\n\n" + _block(question="Original question?")
    )
    id_before = parse_pending_questions(pending_path)[0].id

    pending_path.write_text(
        "# Pending Questions\n\n" + _block(question="Rephrased question?")
    )
    id_after = parse_pending_questions(pending_path)[0].id

    assert id_before != id_after


# ---------------------------------------------------------------------------
# Q6: structured error codes (happy path)
# ---------------------------------------------------------------------------


def test_resolve_by_id_success_returns_structured_fields(pending_path: Path) -> None:
    pending_path.write_text("# Pending Questions\n\n" + _block())
    items = list_unanswered(pending_path)
    qid = items[0]["id"]
    result = resolve_by_id(pending_path, qid, "Confirmed.")
    assert result["ok"] is True
    assert result["error_code"] is None
    assert result["message"] == "ok"
    assert result["resolved_block"] is not None
    assert "[x]" in result["resolved_block"]
    # athenaeum#2460: the legacy block/error aliases were removed.
    assert "block" not in result
    assert "error" not in result


# ---------------------------------------------------------------------------
# Storage wave (athenaeum#3260): every read-modify-write re-plans on conflict
# ---------------------------------------------------------------------------


def _race_once(monkeypatch: pytest.MonkeyPatch, module: object, target: Path, mutate) -> list[int]:
    """Make the first ``module._write_text`` to *target* lose a race.

    *mutate* runs just before that write, standing in for a concurrent writer, so
    the version the caller read is stale and the write conflicts. Returns a list
    that counts the writes to *target* (the second one is the re-planned write).
    """
    real = module._write_text  # type: ignore[attr-defined]
    calls: list[int] = []

    def racing(path: Path, text: str, **kwargs: object) -> str:
        if path == target:
            calls.append(1)
            if len(calls) == 1:
                mutate()
        return real(path, text, **kwargs)

    monkeypatch.setattr(module, "_write_text", racing)
    return calls


class TestStorageConflicts:
    def test_raise_pending_question_replans_against_the_changed_file(
        self, pending_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod

        pending_path.write_text("# Pending Questions\n\n" + _block(entity="First"))

        def concurrent_writer() -> None:
            pending_path.write_text(
                pending_path.read_text() + "\n---\n\n" + _block(entity="Raced In")
            )

        calls = _race_once(monkeypatch, answers_mod, pending_path, concurrent_writer)
        result = answers_mod.raise_pending_question(pending_path, "Agent question?", "ctx")

        assert result["ok"] is True
        assert len(calls) == 2
        text = pending_path.read_text()
        # Neither the existing block, the raced-in block nor the new one was lost.
        assert "First" in text and "Raced In" in text and "Agent question?" in text
        ids = [pq.id for pq in parse_pending_questions(pending_path)]
        assert len(ids) == len(set(ids)) == 3

    def test_raise_pending_question_gives_up_loudly_when_the_file_never_settles(
        self, pending_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod
        from athenaeum import storage

        pending_path.write_text("# Pending Questions\n\n" + _block())

        def always_conflicts(path: Path, text: str, **kwargs: object) -> str:
            raise storage.ConflictError("always")

        monkeypatch.setattr(answers_mod, "_write_text", always_conflicts)
        with pytest.raises(storage.ConflictError):
            answers_mod.raise_pending_question(pending_path, "Q?", "ctx")

    def test_resolve_by_id_replans_against_the_changed_file(
        self, pending_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod

        pending_path.write_text("# Pending Questions\n\n" + _block())
        qid = list_unanswered(pending_path)[0]["id"]

        def concurrent_writer() -> None:
            pending_path.write_text(
                pending_path.read_text() + "\n---\n\n" + _block(entity="Raced In")
            )

        calls = _race_once(monkeypatch, answers_mod, pending_path, concurrent_writer)
        result = answers_mod.resolve_by_id(pending_path, qid, "Series B.")

        assert result["ok"] is True
        assert len(calls) == 2
        text = pending_path.read_text()
        assert "Raced In" in text  # the concurrent block survived
        assert "- [x]" in text and "Series B." in text  # and the answer landed

    def test_resolve_by_id_reports_a_question_answered_by_the_racing_writer(
        self, pending_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod

        pending_path.write_text("# Pending Questions\n\n" + _block())
        qid = list_unanswered(pending_path)[0]["id"]

        def concurrent_writer() -> None:
            pending_path.write_text(
                "# Pending Questions\n\n" + _block(checkbox="[x]", answer="Someone else.")
            )

        _race_once(monkeypatch, answers_mod, pending_path, concurrent_writer)
        result = answers_mod.resolve_by_id(pending_path, qid, "Mine.")
        assert result["ok"] is False
        assert result["error_code"] == "already_answered"
        assert "Someone else." in pending_path.read_text()
        assert "Mine." not in pending_path.read_text()

    def test_ingest_replans_the_primary_rewrite_and_keeps_a_block_raised_meanwhile(
        self, pending_path: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod

        pending_path.write_text(
            "# Pending Questions\n\n"
            + _block(checkbox="[x]", answer="Series B.")
            + "\n---\n\n"
            + _block(entity="Still Open", source="elsewhere.md")
        )

        def concurrent_writer() -> None:
            pending_path.write_text(
                pending_path.read_text() + "\n---\n\n" + _block(entity="Raced In")
            )

        calls = _race_once(monkeypatch, answers_mod, pending_path, concurrent_writer)
        assert ingest_answers(pending_path, _raw_store(raw_root)) == 1

        assert len(calls) == 2
        text = pending_path.read_text()
        assert "Still Open" in text and "Raced In" in text
        assert "Acme Corp" not in text  # the answered block was archived, not kept
        assert "Acme Corp" in (pending_path.parent / "_pending_questions_archive.md").read_text()

    def test_ingest_replans_the_archive_append(
        self, pending_path: Path, raw_root: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod

        archive = pending_path.parent / "_pending_questions_archive.md"
        archive.write_text("# Answered Questions\n\nolder entry\n")
        pending_path.write_text(
            "# Pending Questions\n\n" + _block(checkbox="[x]", answer="Series B.")
        )

        def concurrent_writer() -> None:
            archive.write_text("# Answered Questions\n\nraced-in entry\n\nolder entry\n")

        calls = _race_once(monkeypatch, answers_mod, archive, concurrent_writer)
        assert ingest_answers(pending_path, _raw_store(raw_root)) == 1

        assert len(calls) == 2
        text = archive.read_text()
        assert "raced-in entry" in text and "older entry" in text and "Acme Corp" in text

    def test_answer_note_name_collision_takes_the_next_counter(
        self, tmp_path: Path, store: Any
    ) -> None:
        import athenaeum.answers as answers_mod

        answers_dir = tmp_path / "raw" / "answers"
        first = answers_mod._write_new_answer_note(store, "20260101T000000Z", "acme", "one")
        second = answers_mod._write_new_answer_note(store, "20260101T000000Z", "acme", "two")
        assert (first, second) == (
            "20260101T000000Z-acme.md",
            "20260101T000000Z-acme-1.md",
        )
        assert (answers_dir / first).read_text() == "one"
        assert (answers_dir / second).read_text() == "two"

    def test_reingest_note_race_reuses_the_note_the_winner_wrote(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod
        from athenaeum import storage

        raw_root = tmp_path / "raw"
        raw_root.mkdir()
        pq = PendingQuestion(
            id="abcdef0123456789",
            entity="x",
            source="",
            question="q",
            conflict_type="classification_failed",
            description="d",
            created_at="2026-01-01",
            answered=True,
            answer_lines=["Apply it."],
            raw_block="",
            observation="The retained statement.",
        )
        real_dir_view = storage.dir_view
        winner = raw_root / answers_mod._REINGEST_DIR / "20260102T000000Z-abcdef01.md"

        class RacingFiles:
            """Lets another run create the note between our listing and our put."""

            def __init__(self, files: object) -> None:
                self._files = files
                self._listed = 0

            def list(self, *args: object, **kwargs: object) -> object:
                self._listed += 1
                found = self._files.list(*args, **kwargs)  # type: ignore[attr-defined]
                if self._listed == 1:
                    winner.parent.mkdir(parents=True, exist_ok=True)
                    winner.write_text("winner's note", encoding="utf-8")
                return found

            def __getattr__(self, name: str) -> object:
                return getattr(self._files, name)

        class RacingView:
            def __init__(self, view: object) -> None:
                self.files = RacingFiles(view.files)  # type: ignore[attr-defined]

        monkeypatch.setattr(
            answers_mod.storage,
            "dir_view",
            lambda root, **kw: (
                RacingView(real_dir_view(root, **kw))
                if Path(root) == raw_root / answers_mod._REINGEST_DIR
                else real_dir_view(root, **kw)
            ),
        )
        outcome, detail = answers_mod._apply_reingest_answer(
            pq,
            _raw_store(raw_root),
            [raw_root],
            resolved_at="2026-01-02T00:00:00Z",
            filename_ts="20260102T000000Z",
        )
        assert outcome == "reingested"
        assert winner.name in detail
        assert winner.read_text(encoding="utf-8") == "winner's note"
        assert len(list(winner.parent.glob("*.md"))) == 1

    def test_source_annotation_replans_against_the_changed_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod

        member = tmp_path / "raw" / "auto-memory" / "scope" / "feedback_a.md"
        member.parent.mkdir(parents=True)
        member.write_text("---\ntype: feedback\n---\nBody one.\n", encoding="utf-8")
        pq = PendingQuestion(
            id="aaaaaaaaaaaa",
            entity="x",
            source="auto-memory/scope/feedback_a.md",
            question="q",
            conflict_type="principled",
            description="d",
            created_at="2026-01-01",
            answered=True,
            answer_lines=["Keep the newer fact."],
            raw_block="",
        )

        def concurrent_writer() -> None:
            member.write_text(
                "---\ntype: feedback\n---\nBody one.\nAdded meanwhile.\n", encoding="utf-8"
            )

        calls = _race_once(monkeypatch, answers_mod, member, concurrent_writer)
        edited = answers_mod._writeback_source(pq, [tmp_path / "raw"])

        assert edited == 1
        assert len(calls) == 2
        text = member.read_text(encoding="utf-8")
        assert "Added meanwhile." in text  # the concurrent edit was not overwritten
        assert "Keep the newer fact." in text  # and the annotation landed on top of it


class TestFreetextWritebackConflicts:
    """The LLM-proposed edit is re-proposed against the fresh text after a lost race."""

    @staticmethod
    def _proposer(monkeypatch: pytest.MonkeyPatch) -> list[str]:
        import athenaeum.resolutions as resolutions_mod

        seen_bodies: list[str] = []

        def propose(ruling, sources, passages, client, config=None, usage=None):  # type: ignore[no-untyped-def]
            (path, body), = sources
            seen_bodies.append(body)
            return {path: body.rstrip("\n") + "\nProposed edit.\n"}

        monkeypatch.setattr(resolutions_mod, "propose_freetext_source_edits", propose)
        return seen_bodies

    def test_compiled_page_edit_is_reproposed_against_the_changed_page(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod

        page = tmp_path / "page.md"
        page.write_text("---\nname: Page\n---\nBody.\n", encoding="utf-8")
        seen = self._proposer(monkeypatch)
        pq = PendingQuestion(
            id="bbbbbbbbbbbb",
            entity="x",
            source="s",
            question="q",
            conflict_type="principled",
            description="d",
            created_at="2026-01-01",
            answered=True,
            answer_lines=["Use the newer one."],
            raw_block="",
            conflicting_claims="claim one | claim two",
        )

        def concurrent_writer() -> None:
            page.write_text("---\nname: Page\n---\nBody.\nAdded meanwhile.\n", encoding="utf-8")

        calls = _race_once(monkeypatch, answers_mod, page, concurrent_writer)
        edited = answers_mod._writeback_compiled_page(
            pq, page, "Use the newer one.", client=object(), config=None, usage=None  # type: ignore[arg-type]
        )

        assert edited == 1
        assert len(calls) == 2
        assert len(seen) == 2
        assert "Added meanwhile." in seen[1] and "Added meanwhile." not in seen[0]
        assert "Added meanwhile." in page.read_text(encoding="utf-8")
        assert "Proposed edit." in page.read_text(encoding="utf-8")

    def test_source_edit_is_reproposed_against_the_changed_source(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.answers as answers_mod

        member = tmp_path / "raw" / "auto-memory" / "scope" / "feedback_a.md"
        member.parent.mkdir(parents=True)
        member.write_text("---\ntype: feedback\n---\nBody one.\n", encoding="utf-8")
        seen = self._proposer(monkeypatch)
        pq = PendingQuestion(
            id="cccccccccccc",
            entity="x",
            source="auto-memory/scope/feedback_a.md",
            question="q",
            conflict_type="principled",
            description="d",
            created_at="2026-01-01",
            answered=True,
            answer_lines=["Keep the newer fact."],
            raw_block="",
        )

        def concurrent_writer() -> None:
            member.write_text(
                "---\ntype: feedback\n---\nBody one.\nAdded meanwhile.\n", encoding="utf-8"
            )

        calls = _race_once(monkeypatch, answers_mod, member, concurrent_writer)
        edited = answers_mod._writeback_source(pq, [tmp_path / "raw"], client=object())  # type: ignore[arg-type]

        assert edited == 1
        assert len(calls) == 2
        assert len(seen) == 2 and "Added meanwhile." in seen[1]
        text = member.read_text(encoding="utf-8")
        assert "Added meanwhile." in text and "Proposed edit." in text


class TestStoreAboveTheKnowledgeRoot:
    """A store open at ``<root>`` while the wiki is ``<root>/knowledge/wiki`` (athenaeum#3903).

    No store is open on ``<root>/knowledge``. The path-typed entry points take the
    wiki and raw directories as given; a store-argument refusal at entry would make
    ``ingest_answers`` raise and ``list_unanswered`` drop surface questions.
    """

    def test_ingest_answers_and_list_unanswered_take_the_paths_as_given(
        self, tmp_path: Path, store: Any
    ) -> None:
        kr = tmp_path / "knowledge"
        wiki = kr / "wiki"
        wiki.mkdir(parents=True)
        (kr / "raw" / "answers").mkdir(parents=True)
        (wiki / "beta.md").write_text("---\nname: Acme\naccess: open\n---\nbody\n")
        pending = wiki / "_pending_questions.md"
        pending.write_text(
            f'## [2026-07-30] Entity: "Acme" (from {wiki / "beta.md"})\n'
            "- [ ] Which?\n**Conflict type**: value-mismatch\n**Description**: x.\n\n"
        )

        assert ingest_answers(pending, _raw_store(kr / "raw")) == 0
        listed = list_unanswered(pending)
        assert len(listed) == 1


class TestFieldCorrectionOneSide:
    """``_apply_field_correction`` reads the wiki and knowledge root its store names.

    The wiki is the store's wiki (at *location*) and the knowledge root the store's own.
    """

    @staticmethod
    def _pq() -> PendingQuestion:
        return PendingQuestion(
            id="aaaaaaaaaaaa",
            entity="x",
            source="",
            question="q",
            conflict_type="field-correction",
            description="d",
            created_at="2026-01-01T00:00:00Z",
            answered=True,
            answer_lines=["maybe"],
            raw_block="",
        )

    @staticmethod
    def _wiki_seen(monkeypatch: pytest.MonkeyPatch, store: Any) -> tuple[Path, Path]:
        """Run a ratify far enough to see the wiki and knowledge root it was given."""
        import types

        import athenaeum.answers as answers_mod
        import athenaeum.corrections as corrections_mod
        import athenaeum.storage as storage_mod

        class _Stop(Exception):
            pass

        seen: dict[str, Path] = {}

        def fake_index(
            index_store: Any,
            reader: object = None,
            *,
            location: str | None = None,
            **_: object,
        ) -> None:
            seen["wiki"] = index_store.directory("wiki", location=location)
            raise _Stop

        monkeypatch.setattr(
            corrections_mod,
            "parse_escalated_correction",
            lambda _d: types.SimpleNamespace(
                value_ref=None,
                target={"uid": "person-a"},
                op="set",
                field="current_title",
                value="v",
                schema_version=1,
                correction_id="c",
            ),
        )
        monkeypatch.setattr(storage_mod, "load_entity_index", fake_index)
        monkeypatch.setattr(
            storage_mod,
            "content_reader_for",
            lambda root, config=None: seen.setdefault("root", Path(root)),
        )
        pq = TestFieldCorrectionOneSide._pq()
        pq.answer_lines = ["ratify"]
        with pytest.raises(_Stop):
            answers_mod._apply_field_correction(pq, store, config=None)
        return seen["wiki"], seen["root"]

    def test_a_live_stores_wiki_names_its_knowledge_root(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        (tmp_path / "wiki").mkdir(exist_ok=True)
        wiki, root = self._wiki_seen(monkeypatch, store)
        assert (wiki, root) == (tmp_path / "wiki", tmp_path)
