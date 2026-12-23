"""Integration tests for athenaeum.librarian — discover_raw_files, rebuild_index,
process_one, and the run() pipeline with mocked LLM."""

from __future__ import annotations

import subprocess
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum.models import RawFile, RawFileTooLargeError
from athenaeum.storage import load_entity_index
from tests.test_batch_mode import (
    _open_stores,  # noqa: F401  (autouse: closes _store_over stores)
    _store_over,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def raw_dir(tmp_path: Path) -> Path:
    """Create a raw directory with sample intake files."""
    raw = tmp_path / "raw"
    raw.mkdir()
    sessions = raw / "sessions"
    sessions.mkdir()
    imports = raw / "imports"
    imports.mkdir()

    (sessions / "20240406T120000Z-aabb0011.md").write_text(
        "Met with Alice Zhang from Acme Corp about lean coaching.\n"
    )
    (sessions / "20240406T120100Z-ccdd2233.md").write_text(
        "Explored innovation accounting as a concept.\n"
    )
    (imports / "20240406T130000Z-eeff4455.md").write_text(
        "User mentioned preferring dark mode in all tools.\n"
    )
    # Non-standard filename (should still be discovered)
    (sessions / "random-notes.md").write_text("Some freeform notes.\n")
    # .gitkeep should be skipped
    (sessions / ".gitkeep").write_text("")

    return raw


# ---------------------------------------------------------------------------
# discover_raw_files
# ---------------------------------------------------------------------------


class TestDiscoverRawFiles:
    def test_finds_all_files(self, raw_dir: Path, store, content_reader) -> None:
        from athenaeum.librarian import discover_raw_files

        files = discover_raw_files(store, reader=content_reader)
        # 3 standard + 1 non-standard = 4 (skips .gitkeep)
        assert len(files) == 4

    def test_extracts_metadata(self, raw_dir: Path, store, content_reader) -> None:
        from athenaeum.librarian import discover_raw_files

        files = discover_raw_files(store, reader=content_reader)
        standard = [f for f in files if f.timestamp]
        assert len(standard) == 3
        session_files = [f for f in standard if f.source == "sessions"]
        assert len(session_files) == 2
        import_files = [f for f in standard if f.source == "imports"]
        assert len(import_files) == 1

    def test_non_standard_filename(self, raw_dir: Path, store, content_reader) -> None:
        from athenaeum.librarian import discover_raw_files

        files = discover_raw_files(store, reader=content_reader)
        non_standard = [f for f in files if not f.timestamp]
        assert len(non_standard) == 1
        assert non_standard[0].path.name == "random-notes.md"

    def test_skips_gitkeep(self, raw_dir: Path, store, content_reader) -> None:
        from athenaeum.librarian import discover_raw_files

        files = discover_raw_files(store, reader=content_reader)
        names = [f.path.name for f in files]
        assert ".gitkeep" not in names

    def test_skips_answers_source(self, tmp_path: Path, content_reader, open_test_store) -> None:
        """Issue athenaeum#414: raw/answers/*.md are resolution OUTPUT, not intake.

        Re-discovering them re-feeds already-settled rulings through tier1-2
        classification and tier4 contradiction escalation, so the same ruling
        re-surfaces as fresh pending questions on every run. discover_raw_files
        must exclude the answers/ source entirely, while still discovering
        genuine intake sources sitting alongside it.
        """
        from athenaeum.librarian import discover_raw_files

        raw = tmp_path / "raw"
        answers = raw / "answers"
        answers.mkdir(parents=True)
        sessions = raw / "sessions"
        sessions.mkdir()

        # A resolved-answer fragment (the terminal output of an earlier ruling).
        (answers / "20260711T062202Z-11223344.md").write_text(
            "Kromatic is the primary venture; Krobar.ai is subordinate.\n"
        )
        # A genuine new observation living beside it.
        (sessions / "20260712T090000Z-aabbccdd.md").write_text(
            "Met with a new prospect about lean coaching.\n"
        )

        files = discover_raw_files(open_test_store(tmp_path), reader=content_reader)
        sources = {f.source for f in files}
        assert "answers" not in sources
        assert all(f.path.parent.name != "answers" for f in files)
        # The sibling intake source is still discovered — we did not over-skip.
        assert "sessions" in sources
        assert len(files) == 1

    def test_unconfigured_non_intake_sources_is_unchanged(
        self, raw_dir: Path, store, content_reader
    ) -> None:
        """Issue athenaeum#843: no config key set => byte-identical to before.

        Pins the default: `config=None`, an empty config, and a config whose
        `librarian` block omits the key must all return exactly what the
        pre-athenaeum#843 single-argument call returns.
        """
        from athenaeum.librarian import discover_raw_files

        baseline = discover_raw_files(store, reader=content_reader)
        assert len(baseline) == 4  # same corpus the sibling tests assert

        def refs(files: list[RawFile]) -> list[Path]:
            return sorted(f.path for f in files)

        assert refs(discover_raw_files(store, None, reader=content_reader)) == refs(baseline)
        assert refs(discover_raw_files(store, {}, reader=content_reader)) == refs(baseline)
        assert refs(discover_raw_files(store, {"librarian": {}}, reader=content_reader)) == refs(
            baseline
        )

    def test_configured_non_intake_source_is_excluded(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """Issue athenaeum#843: a listed source dir drops out of discovery.

        The live case: `raw/contact-sync/` holds the contact-sync tool's own
        `sync-*.jsonl` action logs and `*.log` files — operational artifacts,
        not memory content. They match the `*.jsonl` glob and are not batch
        envelopes, so nothing else excludes them. A sibling genuine source
        must stay discovered, so the skip is scoped, not a blanket off-switch.
        """
        from athenaeum.librarian import discover_raw_files

        raw = tmp_path / "raw"
        contact_sync = raw / "contact-sync"
        contact_sync.mkdir(parents=True)
        sessions = raw / "sessions"
        sessions.mkdir()

        # Operational artifacts: a .jsonl action log that is NOT a batch
        # envelope (so the correction-batch check does not exclude it) and a
        # .md report sitting beside it.
        (contact_sync / "sync-2026-08-08.jsonl").write_text(
            '{"action": "dedup", "contact": "a@example.com"}\n'
        )
        (contact_sync / "dedup-2026-08-08.md").write_text("Deduped 41 contacts.\n")
        # A genuine remember()-authored observation in another source.
        (sessions / "20260712T090000Z-aabbccdd.md").write_text(
            "Met with a new prospect about lean coaching.\n"
        )

        config = {"librarian": {"non_intake_sources": ["contact-sync"]}}
        files = discover_raw_files(open_test_store(tmp_path), config, reader=content_reader)

        sources = {f.source for f in files}
        assert "contact-sync" not in sources
        assert all(f.path.parent.name != "contact-sync" for f in files)
        # The sibling intake source is untouched — we did not over-skip.
        assert sources == {"sessions"}
        assert len(files) == 1

        # Without the config the same tree yields all three files, proving the
        # exclusion (not some other filter) is what removed them.
        assert len(discover_raw_files(open_test_store(tmp_path), reader=content_reader)) == 3

    def test_non_intake_sources_tolerates_malformed_config(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """Issue athenaeum#843: a malformed value degrades to empty, never raises.

        Same tolerance contract as the other `librarian.*` list knobs — an
        operator typo must not take the nightly run down.
        """
        from athenaeum.librarian import discover_raw_files

        raw = tmp_path / "raw"
        sessions = raw / "sessions"
        sessions.mkdir(parents=True)
        (sessions / "20260712T090000Z-aabbccdd.md").write_text("An observation.\n")

        for bad in (
            {"librarian": {"non_intake_sources": "sessions"}},  # str, not list
            {"librarian": {"non_intake_sources": None}},
            {"librarian": {"non_intake_sources": 7}},
            {"librarian": "not-a-dict"},
            {"librarian": {"non_intake_sources": [None, 7, {}]}},  # no str members
            {"librarian": {"non_intake_sources": ["", "   "]}},  # blank members
        ):
            files = discover_raw_files(open_test_store(tmp_path), bad, reader=content_reader)
            assert len(files) == 1, f"malformed config changed discovery: {bad!r}"

        # A well-formed list with junk mixed in still honours its string members.
        files = discover_raw_files(
            open_test_store(tmp_path),
            {"librarian": {"non_intake_sources": [None, "sessions", 7]}},
            reader=content_reader,
        )
        assert files == []

    def test_max_content_bytes_defaults_resolved_onto_every_file(
        self, raw_dir: Path, store, content_reader
    ) -> None:
        """Issue athenaeum#898: discover_raw_files is the ONE place that resolves
        the byte bound (env > yaml > default) and sets it on every RawFile it
        returns, so a first ``.content`` read anywhere downstream is bounded
        uniformly."""
        from athenaeum.librarian import discover_raw_files

        files = discover_raw_files(store, reader=content_reader)
        assert files  # sanity: the fixture is non-empty
        assert all(f.max_content_bytes == 5 * 1024 * 1024 for f in files)

    def test_max_content_bytes_honours_config(self, raw_dir: Path, store, content_reader) -> None:
        from athenaeum.librarian import discover_raw_files

        files = discover_raw_files(
            store, {"librarian": {"raw_file_max_bytes": 10}}, reader=content_reader
        )
        assert files
        assert all(f.max_content_bytes == 10 for f in files)

    def test_empty_dir(self, tmp_path: Path, content_reader, open_test_store) -> None:
        from athenaeum.librarian import discover_raw_files

        empty = tmp_path / "empty_kb" / "raw"
        empty.mkdir(parents=True)
        empty_res = open_test_store.for_directory(empty)
        files = discover_raw_files(
            empty_res.store, reader=content_reader, location=empty_res.location
        )
        assert files == []

    def test_nonexistent_dir(self, tmp_path: Path, content_reader, open_test_store) -> None:
        from athenaeum.librarian import discover_raw_files

        missing_res = open_test_store.for_directory(tmp_path / "does_not_exist" / "raw")
        files = discover_raw_files(
            missing_res.store, reader=content_reader, location=missing_res.location
        )
        assert files == []

    def test_characterization_md_corpus_unchanged_by_jsonl_widening(
        self, raw_dir: Path, store, content_reader
    ) -> None:
        """Regression pin (issue athenaeum#797): widening the glob/regex to also
        accept `.jsonl` must not change discovery output over the existing
        `.md`-only fixture corpus one byte. This is the largest-blast-radius
        regression named in the issue — every existing caller of
        `discover_raw_files` depends on this being a no-op for pre-existing
        trees.
        """
        from athenaeum.librarian import discover_raw_files

        files = discover_raw_files(store, reader=content_reader)
        assert len(files) == 4
        assert {f.path.name for f in files} == {
            "20240406T120000Z-aabb0011.md",
            "20240406T120100Z-ccdd2233.md",
            "20240406T130000Z-eeff4455.md",
            "random-notes.md",
        }
        standard = [f for f in files if f.timestamp]
        assert len(standard) == 3
        assert all(f.uuid8 for f in standard)


class TestDiscoverRawFilesCorrections:
    """Issue athenaeum#797, `docs/design/field-corrections.md` §3.1: a correction batch
    lives in the ordinary `raw/<source>/` tree, recognized by shape (its
    first line is a valid batch envelope), not by a reserved subtree. The
    test that matters is that a MALFORMED `.jsonl` still reaches ordinary
    intake — "falls through to ordinary intake" must not silently mean
    "seen by nothing," which is the bug this design removes.
    """

    _VALID_ENVELOPE = (
        '{"record":"batch","schema_version":1,"submitter":"graph-writer",'
        '"batch_id":"20260806T140211Z-9f3ac1d2",'
        '"created_at":"2026-08-06T14:02:11Z"}\n'
        '{"record":"correction","correction_id":"a1b2c3d4e5f60718",'
        '"target":{"uid":"person-alex-doe-a1b2c3d4"},"op":"add",'
        '"field":"backlinks","value":"company-northwind-77aa11bc",'
        '"source":"script:graph-writer","observed_at":"2026-08-06T03:00:00Z"}\n'
    )

    def _mkraw(self, tmp_path: Path) -> Path:
        raw = tmp_path / "raw"
        (raw / "graph-writer").mkdir(parents=True)
        return raw

    def test_valid_envelope_batch_is_skipped(self, tmp_path: Path, store, content_reader) -> None:
        from athenaeum.librarian import discover_raw_files

        raw = self._mkraw(tmp_path)
        batch = raw / "graph-writer" / "20260806T140211Z-9f3ac1d2.jsonl"
        batch.write_text(self._VALID_ENVELOPE)

        files = discover_raw_files(store, reader=content_reader)
        assert files == []

    def test_not_json_reaches_ordinary_intake(self, tmp_path: Path, store, content_reader) -> None:
        from athenaeum.librarian import discover_raw_files

        raw = self._mkraw(tmp_path)
        batch = raw / "graph-writer" / "20260806T140211Z-11111111.jsonl"
        batch.write_text("this is not json at all\nsecond line\n")

        files = discover_raw_files(store, reader=content_reader)
        assert [f.path.name for f in files] == ["20260806T140211Z-11111111.jsonl"]
        assert files[0].timestamp == "20260806T140211Z"
        assert files[0].uuid8 == "11111111"

    def test_valid_json_wrong_record_reaches_ordinary_intake(
        self, tmp_path: Path, store, content_reader
    ) -> None:
        from athenaeum.librarian import discover_raw_files

        raw = self._mkraw(tmp_path)
        batch = raw / "graph-writer" / "20260806T140211Z-22222222.jsonl"
        batch.write_text('{"record":"note","text":"just a note"}\n')

        files = discover_raw_files(store, reader=content_reader)
        assert [f.path.name for f in files] == ["20260806T140211Z-22222222.jsonl"]

    def test_unknown_schema_version_is_set_aside_not_compiled(
        self, tmp_path: Path, store, content_reader
    ) -> None:
        """A batch header declaring an unaccepted `schema_version` is set aside
        (athenaeum#3316): it is neither claimed as a batch nor compiled as
        ordinary prose, and discovery reports it as unsupported. Before
        athenaeum#3316 it fell through to ordinary intake.
        """
        from athenaeum.librarian import discover_raw_files

        raw = self._mkraw(tmp_path)
        batch = raw / "graph-writer" / "20260806T140211Z-33333333.jsonl"
        batch.write_text(
            '{"record":"batch","schema_version":7,"submitter":"x",'
            '"batch_id":"b1","created_at":"2026-08-06T14:02:11Z"}\n'
        )

        unsupported: list[str] = []
        files = discover_raw_files(store, reader=content_reader, unsupported=unsupported)
        assert files == []
        assert unsupported == ["graph-writer/20260806T140211Z-33333333.jsonl"]
        assert batch.exists()

    def test_zero_byte_jsonl_reaches_ordinary_intake(
        self, tmp_path: Path, store, content_reader
    ) -> None:
        from athenaeum.librarian import discover_raw_files

        raw = self._mkraw(tmp_path)
        batch = raw / "graph-writer" / "20260806T140211Z-44444444.jsonl"
        batch.write_text("")

        files = discover_raw_files(store, reader=content_reader)
        assert [f.path.name for f in files] == ["20260806T140211Z-44444444.jsonl"]

    def test_missing_batch_id_reaches_ordinary_intake(
        self, tmp_path: Path, store, content_reader
    ) -> None:
        from athenaeum.librarian import discover_raw_files

        raw = self._mkraw(tmp_path)
        batch = raw / "graph-writer" / "20260806T140211Z-55555555.jsonl"
        batch.write_text(
            '{"record":"batch","schema_version":1,"submitter":"x",'
            '"created_at":"2026-08-06T14:02:11Z"}\n'
        )

        files = discover_raw_files(store, reader=content_reader)
        assert [f.path.name for f in files] == ["20260806T140211Z-55555555.jsonl"]

    def test_malformed_batch_alongside_ordinary_md_both_discovered(
        self, tmp_path: Path, store, content_reader
    ) -> None:
        """A malformed batch must not eclipse ordinary sibling intake, and
        must itself still be discovered (not seen by nothing)."""
        from athenaeum.librarian import discover_raw_files

        raw = self._mkraw(tmp_path)
        malformed = raw / "graph-writer" / "20260806T140211Z-66666666.jsonl"
        malformed.write_text("not json\n")
        note = raw / "graph-writer" / "20260806T150000Z-77777777.md"
        note.write_text("An ordinary observation.\n")
        valid_batch = raw / "graph-writer" / "20260806T160000Z-88888888.jsonl"
        valid_batch.write_text(self._VALID_ENVELOPE)

        files = discover_raw_files(store, reader=content_reader)
        names = {f.path.name for f in files}
        assert names == {
            "20260806T140211Z-66666666.jsonl",
            "20260806T150000Z-77777777.md",
        }


# ---------------------------------------------------------------------------
# RawFile content loading
# ---------------------------------------------------------------------------


class TestRawFileContent:
    def test_lazy_loading(self, raw_dir: Path, content_reader) -> None:
        raw = RawFile(
            path=raw_dir / "sessions" / "20240406T120000Z-aabb0011.md",
            source="sessions",
            timestamp="20240406T120000Z",
            uuid8="aabb0011",
            reader=content_reader,
        )
        # _content is None before access
        assert raw._content is None
        content = raw.content
        assert "Alice Zhang" in content
        # Now cached
        assert raw._content is not None

    def test_ref_format(self, content_reader) -> None:
        raw = RawFile(
            path=Path("/tmp/knowledge/raw/sessions/20240406T120000Z-aabb0011.md"),
            source="sessions",
            timestamp="20240406T120000Z",
            uuid8="aabb0011",
            reader=content_reader,
        )
        assert raw.ref == "sessions/20240406T120000Z-aabb0011.md"

    def test_unbounded_by_default(self, tmp_path: Path, content_reader) -> None:
        """Issue athenaeum#898: ``max_content_bytes=None`` (the default for a
        directly-constructed RawFile, e.g. every test double in this suite
        that predates athenaeum#898) preserves pre-athenaeum#898 behaviour verbatim —
        a large file reads fine with no bound applied."""
        big = tmp_path / "big.md"
        big.write_text("x" * 10_000, encoding="utf-8")
        raw = RawFile(path=big, source="sessions", timestamp="", uuid8="", reader=content_reader)
        assert raw.max_content_bytes is None
        assert len(raw.content) == 10_000

    def test_byte_bound_raises_before_reading(self, tmp_path: Path, content_reader) -> None:
        """Issue athenaeum#898 AC 1: a file over its bound is refused — checked
        via ``stat()``, so no read is attempted (the concrete failure this
        bound exists to prevent: reading a 9.7MB poison file whole)."""
        big = tmp_path / "big.md"
        big.write_text("x" * 1000, encoding="utf-8")
        raw = RawFile(
            path=big,
            source="sessions",
            timestamp="",
            uuid8="",
            max_content_bytes=100,
            reader=content_reader,
        )
        with pytest.raises(RawFileTooLargeError) as excinfo:
            _ = raw.content
        assert excinfo.value.size == 1000
        assert excinfo.value.limit == 100
        assert excinfo.value.ref == raw.ref
        # Never read into memory — _content stays unset on the raised path.
        assert raw._content is None

    def test_oversize_file_is_refused_without_reading_it(
        self, tmp_path: Path, content_reader
    ) -> None:
        """athenaeum#3482, athenaeum#3486: a sparse 256 MiB file against a 1 KiB bound is
        refused with peak allocation far below its size, and no read of more than
        limit+1 bytes is ever requested.

        The spy sits on the injected reader. The spec's first form of this test spied
        ``local.Export.read``, which the reader never calls, so ``all([])`` held with
        nothing checked; both halves here assert on what the reader was asked.
        """
        import tracemalloc

        big = tmp_path / "huge.md"
        with big.open("wb") as fh:
            fh.truncate(256 * 1024 * 1024)

        class Spy:
            """Records every read; ``size`` can be made to lie, as a file that grew would."""

            def __init__(self, reported: int | None) -> None:
                self.reported = reported
                self.asked: list[int | None] = []

            def size(self, path: Path) -> int:
                return content_reader.size(path) if self.reported is None else self.reported

            def read(self, path: Path, max_bytes: int | None = None) -> bytes:
                self.asked.append(max_bytes)
                return content_reader.read(path, max_bytes)

        def make(spy: Spy) -> RawFile:
            return RawFile(
                path=big,
                source="sessions",
                timestamp="",
                uuid8="",
                max_content_bytes=1024,
                reader=spy,
            )

        # (1) the size says it is too large: refused before any read is requested.
        honest = Spy(None)
        raw = make(honest)
        tracemalloc.start()
        try:
            with pytest.raises(RawFileTooLargeError) as excinfo:
                _ = raw.content
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert excinfo.value.size == 256 * 1024 * 1024
        assert peak < 8 * 1024 * 1024
        assert honest.asked == []
        assert raw._content is None

        # (2) the size said it fit but the file is huge: a read IS requested, and it is
        # bounded at limit + 1, so the file is never read whole.
        stale = Spy(10)
        raw = make(stale)
        tracemalloc.start()
        try:
            with pytest.raises(RawFileTooLargeError):
                _ = raw.content
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert stale.asked, "no read was requested, so the bound below checked nothing"
        assert all(a is not None and a <= 1025 for a in stale.asked)
        assert peak < 8 * 1024 * 1024
        assert raw._content is None

    def test_byte_bound_within_limit_reads_normally(self, tmp_path: Path, content_reader) -> None:
        small = tmp_path / "small.md"
        small.write_text("hello", encoding="utf-8")
        raw = RawFile(
            path=small,
            source="sessions",
            timestamp="",
            uuid8="",
            max_content_bytes=100,
            reader=content_reader,
        )
        assert raw.content == "hello"


# ---------------------------------------------------------------------------
# tier0_passthrough
# ---------------------------------------------------------------------------


PASSTHROUGH_RAW = """---
uid: 35297ed5
type: person
name: Nadia Sorensen
access: personal
tags:
  - relationship:dormant
  - tier:warm-b
  - account:kromatic
  - apollo:enriched
google_contact: people/c100000000000000001
emails:
  - nsorensen@example.com
warm_score: 10.8
current_title: SVP and General Manager
current_company: Vantage Systems
linkedin_url: "http://www.linkedin.com/in/nadia-sorensen-0a1b2c3d"
apollo_employment_history:
  - title: SVP and General Manager
    organization_name: Vantage Systems
    current: true
---

# Nadia Sorensen

## Role / Background

_(role / background pending)_
"""


class TestTier0Passthrough:
    """tier0_passthrough must promote pre-structured raw-intake verbatim.

    Custom frontmatter namespaces (relationship:, apollo:, current_title,
    linkedin_url, apollo_employment_history) MUST round-trip unchanged —
    the regression these tests guard against is the LLM-driven Tier 2/3
    path silently dropping any field outside the WikiEntity allowlist.
    """

    def _make_wiki_root(self, tmp_path: Path) -> Path:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        return wiki

    def _make_raw(self, tmp_path: Path, content: str, content_reader) -> RawFile:
        raw_dir = tmp_path / "raw" / "contact-wiki"
        raw_dir.mkdir(parents=True)
        path = raw_dir / "35297ed5-nadia.md"
        path.write_text(content, encoding="utf-8")
        return RawFile(
            path=path, source="contact-wiki", timestamp="", uuid8="", reader=content_reader
        )

    def test_promotes_prestructured_verbatim(self, tmp_path: Path, store, content_reader) -> None:
        from athenaeum.librarian import tier0_passthrough

        wiki = self._make_wiki_root(tmp_path)
        raw = self._make_raw(tmp_path, PASSTHROUGH_RAW, content_reader=content_reader)
        index = load_entity_index(wiki, reader=content_reader)

        entity = tier0_passthrough(raw, index, store, ["person"])

        assert entity is not None
        assert entity.uid == "35297ed5"
        assert entity.name == "Nadia Sorensen"
        out_path = wiki / "35297ed5-nadia-sorensen.md"
        assert out_path.exists()
        written = out_path.read_text(encoding="utf-8")
        # Custom frontmatter namespaces must survive
        for needle in (
            "relationship:dormant",
            "apollo:enriched",
            "current_title: SVP and General Manager",
            "current_company: Vantage Systems",
            "linkedin_url: http://www.linkedin.com/in/nadia-sorensen-0a1b2c3d",
            "apollo_employment_history:",
            "organization_name: Vantage Systems",
        ):
            assert needle in written, f"missing custom field: {needle}"
        # Body preserved
        assert "# Nadia Sorensen" in written

    def test_registers_in_index(self, tmp_path: Path, store, content_reader) -> None:
        from athenaeum.librarian import tier0_passthrough

        wiki = self._make_wiki_root(tmp_path)
        raw = self._make_raw(tmp_path, PASSTHROUGH_RAW, content_reader=content_reader)
        index = load_entity_index(wiki, reader=content_reader)

        tier0_passthrough(raw, index, store, ["person"])

        # Subsequent lookups should find the new entity
        hit = index.lookup("Nadia Sorensen")
        assert hit is not None
        assert hit[0] == "35297ed5"

    def test_idempotent_on_existing_uid(self, tmp_path: Path, store, content_reader) -> None:
        from athenaeum.librarian import tier0_passthrough

        wiki = self._make_wiki_root(tmp_path)
        # Pre-seed wiki with the same uid
        existing = wiki / "35297ed5-nadia-sorensen.md"
        existing.write_text(
            "---\nuid: 35297ed5\ntype: person\nname: Nadia Sorensen\n"
            "access: personal\ntags: [active]\n---\n\n# Nicole\n",
            encoding="utf-8",
        )
        raw = self._make_raw(tmp_path, PASSTHROUGH_RAW, content_reader=content_reader)
        index = load_entity_index(wiki, reader=content_reader)

        result = tier0_passthrough(raw, index, store, ["person"])

        # Already in index — caller falls through to Tier 1/2/3.
        assert result is None
        # Existing wiki page untouched.
        assert "Nicole" in existing.read_text()

    def test_falls_through_when_unstructured(self, tmp_path: Path, store, content_reader) -> None:
        from athenaeum.librarian import tier0_passthrough

        wiki = self._make_wiki_root(tmp_path)
        raw = self._make_raw(
            tmp_path,
            "Met with someone about something. No frontmatter at all.\n",
            content_reader=content_reader,
        )
        index = load_entity_index(wiki, reader=content_reader)

        assert tier0_passthrough(raw, index, store, ["person"]) is None
        # No wiki file written.
        assert list(wiki.glob("*.md")) == []

    def test_falls_through_when_type_not_in_schema(
        self, tmp_path: Path, store, content_reader
    ) -> None:
        from athenaeum.librarian import tier0_passthrough

        wiki = self._make_wiki_root(tmp_path)
        raw = self._make_raw(
            tmp_path,
            "---\nuid: deadbeef\ntype: alien\nname: E.T.\n---\n\nbody\n",
            content_reader=content_reader,
        )
        index = load_entity_index(wiki, reader=content_reader)

        assert tier0_passthrough(raw, index, store, ["person"]) is None

    def test_dry_run_does_not_write(self, tmp_path: Path, store, content_reader) -> None:
        from athenaeum.librarian import tier0_passthrough

        wiki = self._make_wiki_root(tmp_path)
        raw = self._make_raw(tmp_path, PASSTHROUGH_RAW, content_reader=content_reader)
        index = load_entity_index(wiki, reader=content_reader)

        entity = tier0_passthrough(
            raw,
            index,
            store,
            ["person"],
            dry_run=True,
        )

        assert entity is not None  # caller still gets the entity descriptor
        assert list(wiki.glob("*.md")) == []  # but nothing on disk

    def test_provenance_round_trips_byte_for_byte(
        self, tmp_path: Path, store, content_reader
    ) -> None:
        """source + field_sources must round-trip raw → wiki unchanged."""
        from athenaeum.librarian import tier0_passthrough

        wiki = self._make_wiki_root(tmp_path)
        sourced = (
            "---\n"
            "uid: 7a8b9c01\n"
            "type: person\n"
            "name: Sourced Sam\n"
            "access: personal\n"
            "tags:\n"
            "  - relationship:active\n"
            "current_title: VP Eng\n"
            "source: api:apollo:2026-05-07\n"
            "field_sources:\n"
            "  emails: api:apollo:2026-05-07\n"
            "  current_title: linkedin:sourced-sam-1234\n"
            "---\n"
            "\n"
            "# Sourced Sam\n"
        )
        raw = self._make_raw(tmp_path, sourced, content_reader=content_reader)
        index = load_entity_index(wiki, reader=content_reader)

        entity = tier0_passthrough(raw, index, store, ["person"])
        assert entity is not None

        out = (wiki / "7a8b9c01-sourced-sam.md").read_text(encoding="utf-8")
        # Exact lines preserved (yaml.dump default_flow_style=False emits
        # the same form on round-trip for these scalar values).
        assert "source: api:apollo:2026-05-07" in out
        assert "field_sources:" in out
        assert "  emails: api:apollo:2026-05-07" in out
        assert "  current_title: linkedin:sourced-sam-1234" in out

    def test_per_value_field_sources_round_trip(
        self, tmp_path: Path, store, content_reader
    ) -> None:
        """Per-value field_sources list shape (athenaeum#102) must round-trip
        byte-for-byte through tier0_passthrough — the shape contract in
        docs/design/provenance-shape.md §3."""
        from athenaeum.librarian import tier0_passthrough

        wiki = self._make_wiki_root(tmp_path)
        sourced = (
            "---\n"
            "uid: 9b8c7d61\n"
            "type: person\n"
            "name: Per Value Pat\n"
            "access: personal\n"
            "emails:\n"
            "  - pat@example.com\n"
            "  - pat@example.net\n"
            "field_sources:\n"
            "  emails:\n"
            "    - value: pat@example.com\n"
            "      source: api:apollo:2026-04-29\n"
            "    - value: pat@example.net\n"
            "      source: linkedin:patshandle\n"
            "---\n"
            "\n"
            "# Per Value Pat\n"
        )
        raw = self._make_raw(tmp_path, sourced, content_reader=content_reader)
        index = load_entity_index(wiki, reader=content_reader)

        entity = tier0_passthrough(raw, index, store, ["person"])
        assert entity is not None

        out_path = wiki / "9b8c7d61-per-value-pat.md"
        out = out_path.read_text(encoding="utf-8")

        # Byte-for-byte contract from docs/design/provenance-shape.md §3:
        # tier0 stamps ``created`` (when missing) + ``updated``, then
        # renders the meta verbatim. Reconstruct the expected bytes
        # rather than relying on substring checks.
        from athenaeum.models import parse_frontmatter, render_frontmatter

        expected_meta, expected_body = parse_frontmatter(sourced)
        today = date.today().isoformat()
        expected_meta["created"] = today
        expected_meta["updated"] = today
        expected = render_frontmatter(expected_meta) + "\n" + expected_body
        assert out == expected

        # And the per-value list shape parses back as a list of
        # ``{value, source}`` records.
        meta, _ = parse_frontmatter(out)
        emails_fs = meta["field_sources"]["emails"]
        assert isinstance(emails_fs, list)
        assert {e["value"] for e in emails_fs} == {"pat@example.com", "pat@example.net"}


class TestTier0HandleUpsert:
    """Deterministic source-handle seed onto an EXISTING entity (issue athenaeum#486).

    The end-to-end round-trip (raw intake → compile → frontmatter → registry)
    and idempotency are covered in ``tests/test_registry.py``; these lock the
    eligibility gate so a re-seed engages the upsert and everything else falls
    through to the LLM tiers unchanged.
    """

    def _make_raw(self, tmp_path: Path, content: str, content_reader) -> RawFile:
        raw_dir = tmp_path / "raw" / "contact-wiki"
        raw_dir.mkdir(parents=True)
        path = raw_dir / "seed.md"
        path.write_text(content, encoding="utf-8")
        return RawFile(
            path=path, source="contact-wiki", timestamp="", uuid8="", reader=content_reader
        )

    def _existing(self, wiki: Path, extra_fm: str = "") -> Path:
        wiki.mkdir(parents=True, exist_ok=True)
        page = wiki / "company-x-x.md"
        page.write_text(
            "---\nuid: company-x\ntype: company\nname: X\naccess: internal\n"
            f"{extra_fm}---\n\n# X\n\nBody.\n",
            encoding="utf-8",
        )
        return page

    def test_merges_handles_onto_existing_page(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        page = self._existing(wiki)
        raw = self._make_raw(
            tmp_path,
            "---\nuid: company-x\ntype: company\nname: X\n"
            "domains:\n  - x.example\n---\n\n# X\n\nseed\n",
            content_reader=content_reader,
        )
        index = load_entity_index(wiki, reader=content_reader)

        out = tier0_handle_upsert(raw, index, open_test_store(wiki.parent), ["company"])
        assert out is not None
        entity, changed = out
        assert changed is True
        assert entity.uid == "company-x"
        assert "domains:" in page.read_text()
        assert "x.example" in page.read_text()
        # Body untouched — not flattened into it.
        assert "Body." in page.read_text()

    def test_reseed_no_delta_is_noop(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        page = self._existing(wiki, extra_fm="domains:\n  - x.example\n")
        before = page.read_text(encoding="utf-8")
        raw = self._make_raw(
            tmp_path,
            "---\nuid: company-x\ntype: company\nname: X\n"
            "domains:\n  - x.example\n---\n\n# X\n\nseed\n",
            content_reader=content_reader,
        )
        out = tier0_handle_upsert(
            raw,
            load_entity_index(wiki, reader=content_reader),
            open_test_store(wiki.parent),
            ["company"],
        )
        assert out is not None
        _, changed = out
        assert changed is False
        assert page.read_text(encoding="utf-8") == before  # byte-for-byte stable

    def test_dry_run_does_not_write(self, tmp_path: Path, content_reader, open_test_store) -> None:
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        page = self._existing(wiki)
        before = page.read_text(encoding="utf-8")
        raw = self._make_raw(
            tmp_path,
            "---\nuid: company-x\ntype: company\nname: X\n"
            "domains:\n  - x.example\n---\n\n# X\n\nseed\n",
            content_reader=content_reader,
        )
        out = tier0_handle_upsert(
            raw,
            load_entity_index(wiki, reader=content_reader),
            open_test_store(wiki.parent),
            ["company"],
            dry_run=True,
        )
        assert out is not None and out[1] is True  # reports a delta...
        assert page.read_text(encoding="utf-8") == before  # ...but writes nothing

    def test_new_entity_falls_through(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """No existing page → tier0_passthrough owns it; upsert declines."""
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        raw = self._make_raw(
            tmp_path,
            "---\nuid: company-x\ntype: company\nname: X\n"
            "domains:\n  - x.example\n---\n\n# X\n\nseed\n",
            content_reader=content_reader,
        )
        assert (
            tier0_handle_upsert(
                raw,
                load_entity_index(wiki, reader=content_reader),
                open_test_store(wiki.parent),
                ["company"],
            )
            is None
        )

    def test_prestructured_but_no_handles_falls_through(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """An ordinary note re-intake (no source handles) is left to the LLM tiers."""
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        self._existing(wiki)
        raw = self._make_raw(
            tmp_path,
            "---\nuid: company-x\ntype: company\nname: X\n---\n\n# X\n\nnew note\n",
            content_reader=content_reader,
        )
        assert (
            tier0_handle_upsert(
                raw,
                load_entity_index(wiki, reader=content_reader),
                open_test_store(wiki.parent),
                ["company"],
            )
            is None
        )

    def test_unstructured_and_wrong_type_fall_through(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        self._existing(wiki)
        index = load_entity_index(wiki, reader=content_reader)
        # No frontmatter at all.
        raw_none = self._make_raw(
            tmp_path, "just prose, no frontmatter\n", content_reader=content_reader
        )
        assert (
            tier0_handle_upsert(
                raw_none,
                index,
                open_test_store(wiki.parent),
                ["company"],
            )
            is None
        )
        # type not in the allowlist.
        raw_bad = RawFile(
            path=self._make_raw(
                tmp_path / "b",
                "---\nuid: company-x\ntype: alien\nname: X\ndomains:\n  - x.example\n---\n\nseed\n",
                content_reader=content_reader,
            ).path,
            source="contact-wiki",
            timestamp="",
            uuid8="",
            reader=content_reader,
        )
        assert (
            tier0_handle_upsert(
                raw_bad,
                index,
                open_test_store(wiki.parent),
                ["company"],
            )
            is None
        )

    # --- athenaeum#692: a seed with source handles + type/name but NO uid must resolve
    # the existing entity by name and land as frontmatter, not degrade to prose.

    def test_uid_less_seed_resolves_by_name_and_merges(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        page = self._existing(wiki)  # uid: company-x, name: X
        raw = self._make_raw(
            tmp_path,
            # No `uid:` — the realistic shape (the seed names the entity, not its
            # internal wiki uid).
            "---\ntype: company\nname: X\ndomains:\n  - x.example\n---\n\nseed\n",
            content_reader=content_reader,
        )
        out = tier0_handle_upsert(
            raw,
            load_entity_index(wiki, reader=content_reader),
            open_test_store(wiki.parent),
            ["company"],
        )
        assert out is not None
        entity, changed = out
        assert changed is True
        assert entity.uid == "company-x"  # resolved by name
        text = page.read_text()
        assert "domains:" in text and "x.example" in text  # landed as frontmatter
        assert "Body." in text  # body untouched, not flattened into it

    def test_uid_less_seed_resolves_by_alias(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        page = self._existing(wiki, extra_fm="aliases:\n  - Xco\n")
        raw = self._make_raw(
            tmp_path,
            "---\ntype: company\nname: Xco\ndomains:\n  - x.example\n---\n\nseed\n",
            content_reader=content_reader,
        )
        out = tier0_handle_upsert(
            raw,
            load_entity_index(wiki, reader=content_reader),
            open_test_store(wiki.parent),
            ["company"],
        )
        assert out is not None and out[1] is True
        assert "x.example" in page.read_text()

    def test_uid_less_reseed_is_idempotent_noop(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        page = self._existing(wiki, extra_fm="domains:\n  - x.example\n")
        before = page.read_text(encoding="utf-8")
        raw = self._make_raw(
            tmp_path,
            "---\ntype: company\nname: X\ndomains:\n  - x.example\n---\n\nseed\n",
            content_reader=content_reader,
        )
        out = tier0_handle_upsert(
            raw,
            load_entity_index(wiki, reader=content_reader),
            open_test_store(wiki.parent),
            ["company"],
        )
        assert out is not None and out[1] is False
        assert page.read_text(encoding="utf-8") == before  # byte-for-byte stable

    def test_uid_less_seed_without_handles_falls_through(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """A uid-less raw carrying no source handles is left to the LLM tiers."""
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        self._existing(wiki)
        raw = self._make_raw(
            tmp_path,
            "---\ntype: company\nname: X\n---\n\njust a note\n",
            content_reader=content_reader,
        )
        assert (
            tier0_handle_upsert(
                raw,
                load_entity_index(wiki, reader=content_reader),
                open_test_store(wiki.parent),
                ["company"],
            )
            is None
        )

    def test_uid_less_seed_naming_no_entity_declines_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader, open_test_store
    ) -> None:
        """A handle seed that resolves to no existing entity fails LOUDLY (WARNING)
        rather than silently degrading to prose — the athenaeum#692 defect."""
        import logging

        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        self._existing(wiki)  # only entity "X" exists
        raw = self._make_raw(
            tmp_path,
            "---\ntype: company\nname: Nonesuch\ndomains:\n  - n.example\n---\n\nseed\n",
            content_reader=content_reader,
        )
        with caplog.at_level(logging.WARNING):
            assert (
                tier0_handle_upsert(
                    raw,
                    load_entity_index(wiki, reader=content_reader),
                    open_test_store(wiki.parent),
                    ["company"],
                )
                is None
            )
        assert any("names no existing entity" in r.getMessage() for r in caplog.records)

    def test_uid_less_seed_cross_type_declines(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """A name that resolves to a same-named entity of a DIFFERENT type is not
        upserted cross-type."""
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        # Existing entity named "X" is a person, not a company.
        (wiki / "person-x.md").write_text(
            "---\nuid: person-x\ntype: person\nname: X\naccess: internal\n---\n\n# X\n\nBody.\n",
            encoding="utf-8",
        )
        raw = self._make_raw(
            tmp_path,
            "---\ntype: company\nname: X\ndomains:\n  - x.example\n---\n\nseed\n",
            content_reader=content_reader,
        )
        assert (
            tier0_handle_upsert(
                raw,
                load_entity_index(wiki, reader=content_reader),
                open_test_store(wiki.parent),
                ["company", "person"],
            )
            is None
        )
        assert "x.example" not in (wiki / "person-x.md").read_text()

    # --- athenaeum#845: the eligibility gate's FAILURE branches. The tests above
    # cover the happy paths plus a single-page cross-type decline; these pin the
    # AMBIGUOUS-match branch (two same-named entities of DIFFERENT type) and the
    # remaining missing-condition branches. Every one asserts the actual
    # contract read off the gate code — clean fallthrough (`None`) with the
    # page left byte-for-byte unchanged — not merely "does not crash". The
    # fallthrough matters because a raw that reaches the LLM tiers has its
    # structured handle block flattened into page-body prose, which is the
    # exact defect athenaeum#692 shipped a fix for.

    def _two_same_named(self, wiki: Path) -> tuple[Path, Path]:
        """Two entities both named "X", of different `type`, as separate pages.

        Returns ``(company_page, person_page)``. `EntityIndex._load` walks
        ``sorted(wiki_root.glob("*.md"))`` and assigns ``_by_name[name.lower()]``
        unconditionally, so the LAST page in sorted filename order wins the
        name key outright — the earlier one becomes unreachable by name. These
        filenames make that ordering explicit: ``company-x.md`` sorts BEFORE
        ``person-x.md``, so the person page is the winner.
        """
        wiki.mkdir(parents=True, exist_ok=True)
        company = wiki / "company-x.md"
        company.write_text(
            "---\nuid: company-x\ntype: company\nname: X\naccess: internal\n"
            "---\n\n# X\n\nCompany body.\n",
            encoding="utf-8",
        )
        person = wiki / "person-x.md"
        person.write_text(
            "---\nuid: person-x\ntype: person\nname: X\naccess: internal\n"
            "---\n\n# X\n\nPerson body.\n",
            encoding="utf-8",
        )
        return company, person

    def test_ambiguous_name_index_resolves_to_last_sorted_page(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Two same-named entities collide on one name key; last sorted wins.

        Pinned directly at the index level so the two gate tests below read
        unambiguously — they assert on WHICH page the seed reaches, and that
        depends entirely on this collision. `lookup` takes no disambiguation
        parameter, and its return carries no ambiguity signal (issue athenaeum#1169
        added a `.type` field to the return value, but that is the WINNING
        page's own type -- it says nothing about the loser), so the loser is
        simply not reachable by name.
        """
        wiki = tmp_path / "wiki"
        _company, person = self._two_same_named(wiki)

        resolved = load_entity_index(wiki, reader=content_reader).lookup("X")
        assert resolved is not None
        resolved_uid, resolved_path = resolved.uid, resolved.path
        assert (resolved_uid, resolved_path) == ("person-x", person)
        assert resolved.type == "person"

    def test_ambiguous_name_match_cross_type_declines_and_writes_nothing(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader, open_test_store
    ) -> None:
        """Ambiguous name + seed type != winner's type -> clean fallthrough.

        The seed declares `company` and a company page named "X" DOES exist,
        but the name key resolves to the person page, so the cross-type guard
        declines. Note what this pins: the seed cannot reach its correctly-
        typed page, because resolution is name-first and type is only checked
        afterwards as a veto. That is the current contract, asserted as-is —
        athenaeum#845 is explicitly coverage-only, no gate-logic change.
        """
        import logging

        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        company, person = self._two_same_named(wiki)
        company_before = company.read_text(encoding="utf-8")
        person_before = person.read_text(encoding="utf-8")

        raw = self._make_raw(
            tmp_path,
            "---\ntype: company\nname: X\ndomains:\n  - x.example\n---\n\nseed\n",
            content_reader=content_reader,
        )
        with caplog.at_level(logging.WARNING):
            out = tier0_handle_upsert(
                raw,
                load_entity_index(wiki, reader=content_reader),
                open_test_store(wiki.parent),
                ["company", "person"],
            )

        assert out is None  # falls through to the LLM tiers
        assert any(
            "declares type company" in r.getMessage() and "is type person" in r.getMessage()
            for r in caplog.records
        ), "cross-type decline must fail loudly, not silently"
        # NEITHER page is touched — no cross-type write, and no write to the
        # same-typed page the seed was actually aiming at.
        assert company.read_text(encoding="utf-8") == company_before
        assert person.read_text(encoding="utf-8") == person_before

    def test_ambiguous_name_match_upserts_only_the_winning_page(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """Ambiguous name + seed type == winner's type -> upserts the winner only.

        The mirror of the test above: when the seed's type happens to match the
        page that won the name key, the upsert proceeds normally and the other
        same-named entity is left untouched. Together the pair document that
        ambiguity is resolved silently by filename sort order, not by type.
        """
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        company, person = self._two_same_named(wiki)
        company_before = company.read_text(encoding="utf-8")

        raw = self._make_raw(
            tmp_path,
            # `linkedin_url` is a real SCALAR_HANDLE_KEY; `emails` is NOT a
            # source handle (see registry.SOURCE_HANDLE_KEYS), so seeding it
            # would decline on "no populated handles" and never reach the
            # branch under test.
            "---\ntype: person\nname: X\nlinkedin_url: https://linkedin.com/in/x\n---\n\nseed\n",
            content_reader=content_reader,
        )
        out = tier0_handle_upsert(
            raw,
            load_entity_index(wiki, reader=content_reader),
            open_test_store(wiki.parent),
            ["company", "person"],
        )

        assert out is not None
        entity, changed = out
        assert changed is True
        assert entity.uid == "person-x"
        person_text = person.read_text(encoding="utf-8")
        assert "linkedin.com/in/x" in person_text  # landed as frontmatter...
        assert "Person body." in person_text  # ...body not flattened
        # The same-named company entity is untouched.
        assert company.read_text(encoding="utf-8") == company_before

    def test_missing_condition_branches_fall_through_unchanged(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """Each individually-missing eligibility condition declines cleanly.

        One case per gate clause, each asserted to return `None` AND leave the
        existing page byte-for-byte unchanged. This is a CONTRACT table: it
        pins the observable outcome (clean fallthrough, nothing written) for
        every malformed seed shape.

        It is deliberately not the whole story for any single clause. Several
        shapes here are declined by more than one gate — e.g. an off-allowlist
        `type: alien` also mismatches the resolved page's type, so the
        downstream cross-type guard would decline it even if the allowlist gate
        were deleted. `test_type_allowlist_gate_declines_in_isolation` pins
        that clause on its own; this table pins the aggregate behaviour.
        """
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        page = self._existing(wiki)  # uid: company-x, type: company, name: X
        before = page.read_text(encoding="utf-8")
        index = load_entity_index(wiki, reader=content_reader)

        handles = "domains:\n  - x.example\n"
        cases = {
            "type not in allowlist": f"---\ntype: alien\nname: X\n{handles}---\n\nseed\n",
            "type missing": f"---\nname: X\n{handles}---\n\nseed\n",
            "type empty": f"---\ntype: ''\nname: X\n{handles}---\n\nseed\n",
            "name missing": f"---\ntype: company\n{handles}---\n\nseed\n",
            "name empty": f"---\ntype: company\nname: ''\n{handles}---\n\nseed\n",
            "no populated handles": "---\ntype: company\nname: X\n---\n\nseed\n",
            "no frontmatter at all": "just prose, no frontmatter\n",
            "uid declared but unknown to the index": (
                f"---\nuid: company-nope\ntype: company\nname: X\n{handles}---\n\nseed\n"
            ),
        }

        for label, content in cases.items():
            raw_dir = tmp_path / "raws" / label.replace(" ", "-")
            raw_dir.mkdir(parents=True)
            raw_path = raw_dir / "seed.md"
            raw_path.write_text(content, encoding="utf-8")
            raw = RawFile(
                path=raw_path, source="contact-wiki", timestamp="", uuid8="", reader=content_reader
            )

            assert (
                tier0_handle_upsert(raw, index, open_test_store(wiki.parent), ["company"]) is None
            ), f"{label}: expected a clean fallthrough to the LLM tiers"
            assert (
                page.read_text(encoding="utf-8") == before
            ), f"{label}: declined but still wrote to the page"

    def test_type_allowlist_gate_declines_in_isolation(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """The `type not in valid_types` gate, isolated from every other clause.

        Deliberately NOT the obvious shape. Seeding an off-allowlist type like
        `alien` against a `company` page proves nothing: the seed's type also
        mismatches the resolved page's type, so the DOWNSTREAM cross-type guard
        declines and the assertion passes even with the allowlist gate deleted
        (verified by mutation — removing the gate left that shape green).

        Here the seed and the existing page are both `company`, so the
        cross-type guard cannot fire and every other clause is satisfied; the
        allowlist is narrowed to `["person"]` instead. The ONLY thing that can
        decline this seed is the allowlist gate — deleting it makes the upsert
        proceed and this test fail, which is what makes it a regression test.
        """
        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        page = self._existing(wiki)  # type: company
        before = page.read_text(encoding="utf-8")
        raw = self._make_raw(
            tmp_path,
            "---\ntype: company\nname: X\ndomains:\n  - x.example\n---\n\nseed\n",
            content_reader=content_reader,
        )

        # Everything else about this seed is eligible; only `company` being
        # absent from the allowlist stands in the way.
        assert (
            tier0_handle_upsert(
                raw,
                load_entity_index(wiki, reader=content_reader),
                open_test_store(wiki.parent),
                ["person"],
            )
            is None
        )
        assert page.read_text(encoding="utf-8") == before

        # Control: widen the allowlist to include `company` and the SAME seed
        # now upserts — proving the decline above was the allowlist, not some
        # other unmet condition.
        out = tier0_handle_upsert(
            raw,
            load_entity_index(wiki, reader=content_reader),
            open_test_store(wiki.parent),
            ["company"],
        )
        assert out is not None and out[1] is True
        assert "x.example" in page.read_text(encoding="utf-8")

    def test_uid_less_seed_matching_non_entity_page_declines_loudly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader, open_test_store
    ) -> None:
        """A name matching a uid-less (non-entity-format) page declines LOUDLY.

        `EntityIndex._load` registers every page's name in `_by_name`, but only
        a page carrying a `uid` joins `_entity_format_paths`. So a plain note
        titled "Y" is reachable by name yet is not a source-handle target: the
        gate must surface it at WARNING and leave it alone, rather than write
        handle frontmatter onto a non-entity page.
        """
        import logging

        from athenaeum.librarian import tier0_handle_upsert

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        note = wiki / "y-note.md"
        note.write_text(
            "---\nname: Y\naccess: internal\n---\n\n# Y\n\nA plain note.\n",
            encoding="utf-8",
        )
        before = note.read_text(encoding="utf-8")

        raw = self._make_raw(
            tmp_path,
            "---\ntype: company\nname: Y\ndomains:\n  - y.example\n---\n\nseed\n",
            content_reader=content_reader,
        )
        with caplog.at_level(logging.WARNING):
            assert (
                tier0_handle_upsert(
                    raw,
                    load_entity_index(wiki, reader=content_reader),
                    open_test_store(wiki.parent),
                    ["company"],
                )
                is None
            )

        assert any("matched a non-entity page" in r.getMessage() for r in caplog.records)
        assert note.read_text(encoding="utf-8") == before


# ---------------------------------------------------------------------------
# athenaeum#1109: a populated source-handle seed that tier0 cannot place (no
# uid, names no existing entity) must not be allowed to fall all the way
# through Tier 2/3 and compile with its handles silently folded into prose —
# it must fail loudly instead.
# ---------------------------------------------------------------------------


class TestUnplaceableSourceHandleFailsLoudly:
    @staticmethod
    def _resp(text: str) -> MagicMock:
        r = MagicMock()
        r.content = [MagicMock(text=text)]
        return r

    def test_new_entity_seed_with_handles_and_no_uid_raises_instead_of_compiling(
        self, tmp_path: Path, content_reader
    ) -> None:
        """A raw carrying populated source handles for a genuinely NEW entity
        (no ``uid``, and no existing page for its name) is ineligible for
        ``tier0_passthrough`` (requires a uid) AND for ``tier0_handle_upsert``
        (only upserts onto an EXISTING page) — see athenaeum#692's decline branch.
        Before this fix it fell through to Tier 2/3, which has no schema
        awareness of the handle keys and would compile a page for it with the
        handles nowhere in the frontmatter (folded into prose, if anywhere at
        all): the exact defect athenaeum#1109 describes. It must now raise
        ``UnplaceableSourceHandleError`` and write NOTHING for this raw.
        """
        import json

        from athenaeum.librarian import process_one
        from athenaeum.registry import UnplaceableSourceHandleError

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        raw_path = tmp_path / "raw" / "seed-new-co.md"
        raw_path.parent.mkdir(parents=True)
        raw_path.write_text(
            "---\n"
            "type: company\n"
            "name: Widgetsmith\n"
            "domains:\n  - widgetsmith.example\n"
            "linkedin_url: https://www.linkedin.com/company/widgetsmith\n"
            "---\n\n"
            "New vendor, seeded with source handles, no internal uid known.\n",
            encoding="utf-8",
        )
        raw = RawFile(
            path=raw_path, source="contact-wiki", timestamp="", uuid8="", reader=content_reader
        )

        classify_client = MagicMock()
        classify_client.messages.create.return_value = self._resp(
            json.dumps(
                [
                    {
                        "name": "Widgetsmith",
                        "entity_type": "company",
                        "tags": [],
                        "access": "internal",
                        "observations": "New vendor.",
                    }
                ]
            )
        )
        write_client = MagicMock()
        write_client.messages.create.return_value = self._resp(
            "# Widgetsmith\n\nNew vendor.\n"
        )

        with pytest.raises(UnplaceableSourceHandleError) as excinfo:
            process_one(
                raw,
                load_entity_index(wiki_root, reader=content_reader),
                wiki_root,
                classify_client,
                valid_types=["company"],
                valid_tags=[],
                valid_access=["open", "internal", "confidential", "personal"],
                write_client=write_client,
            )

        assert "domains" in str(excinfo.value)
        assert "linkedin_url" in str(excinfo.value)
        # Nothing was written for this raw — no partial, prose-only page.
        assert list(wiki_root.glob("*.md")) == []

    def test_handles_that_do_reach_frontmatter_do_not_raise(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Control: a populated-handle seed that resolves normally through
        tier0 (existing entity, matched by name) is unaffected — the check
        only fires when NOTHING written for the raw carries the handle."""
        from athenaeum.librarian import process_one

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        (wiki_root / "company-acme-acme.md").write_text(
            "---\nuid: company-acme\ntype: company\nname: Acme\naccess: internal\n"
            "---\n\n# Acme\n\nBody.\n",
            encoding="utf-8",
        )
        raw_path = tmp_path / "raw" / "seed-acme.md"
        raw_path.parent.mkdir(parents=True)
        raw_path.write_text(
            "---\ntype: company\nname: Acme\ndomains:\n  - acme.example\n---\n\nseed\n",
            encoding="utf-8",
        )
        raw = RawFile(
            path=raw_path, source="contact-wiki", timestamp="", uuid8="", reader=content_reader
        )

        result = process_one(
            raw,
            load_entity_index(wiki_root, reader=content_reader),
            wiki_root,
            client=MagicMock(),  # never called — tier0_handle_upsert handles it
            valid_types=["company"],
            valid_tags=[],
            valid_access=["open", "internal", "confidential", "personal"],
        )
        assert result.updated == ["company-acme"]
        assert "acme.example" in (wiki_root / "company-acme-acme.md").read_text()


# ---------------------------------------------------------------------------
# rebuild_index
# ---------------------------------------------------------------------------


class TestRebuildIndex:
    def test_creates_index(self, wiki_dir: Path, open_test_store) -> None:
        from athenaeum.librarian import rebuild_index

        rebuild_index(open_test_store(wiki_dir.parent))
        index_path = wiki_dir / "_index.md"
        assert index_path.exists()
        content = index_path.read_text()
        assert "# Knowledge Wiki Index" in content
        assert "Acme Corp" in content

    def test_groups_by_type(self, wiki_dir: Path, open_test_store) -> None:
        from athenaeum.librarian import rebuild_index

        rebuild_index(open_test_store(wiki_dir.parent))
        content = (wiki_dir / "_index.md").read_text()
        assert "## Company" in content
        assert "## Project" in content

    def test_empty_wiki(self, tmp_path: Path, open_test_store) -> None:
        from athenaeum.librarian import rebuild_index

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        rebuild_index(open_test_store(tmp_path))
        content = (wiki / "_index.md").read_text()
        assert "Total entities: 0" in content

    def test_skips_underscore_files(self, wiki_dir: Path, open_test_store) -> None:
        from athenaeum.librarian import rebuild_index

        # Add an underscore file that should not appear in index
        (wiki_dir / "_config.md").write_text("---\nname: Config\ntype: tool\n---\n")
        rebuild_index(open_test_store(wiki_dir.parent))
        content = (wiki_dir / "_index.md").read_text()
        assert "Config" not in content


# ---------------------------------------------------------------------------
# process_one — per-knob client routing (issue athenaeum#841)
#
# ``process_one`` threads TWO clients: ``client`` (Tier 2 / the ``classify``
# knob) and ``write_client`` (Tier 3 / the ``write`` knob). Proves each tier
# reaches ONLY the client for its own knob — a regression that collapses
# them back onto one shared client either starves one fake of its expected
# call or exhausts the other's side_effect early.
# ---------------------------------------------------------------------------


class TestProcessOnePerKnobClientRouting:
    @staticmethod
    def _raw_file(tmp_path: Path, content_reader) -> RawFile:
        raw_path = tmp_path / "raw" / "note.md"
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(
            "Talked with Priya Shah about the new onboarding flow.\n",
            encoding="utf-8",
        )
        return RawFile(
            path=raw_path,
            source="claude-session",
            timestamp="",
            uuid8="deadbeef",
            reader=content_reader,
        )

    @staticmethod
    def _resp(text: str) -> MagicMock:
        r = MagicMock()
        r.content = [MagicMock(text=text)]
        return r

    def test_tier2_uses_classify_client_tier3_uses_write_client(
        self, tmp_path: Path, content_reader
    ) -> None:
        import json

        from athenaeum.librarian import process_one

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        raw = self._raw_file(tmp_path, content_reader=content_reader)

        classify_client = MagicMock()
        classify_client.messages.create.return_value = self._resp(
            json.dumps(
                [
                    {
                        "name": "Priya Shah onboarding note",
                        "entity_type": "reference",
                        "tags": [],
                        "access": "internal",
                        "observations": "Discussed the new onboarding flow.",
                    }
                ]
            )
        )
        write_client = MagicMock()
        write_client.messages.create.return_value = self._resp(
            "# Priya Shah onboarding note\n\nDiscussed the new onboarding flow.\n"
        )

        result = process_one(
            raw,
            load_entity_index(wiki_root, reader=content_reader),
            wiki_root,
            classify_client,
            valid_types=["reference", "person"],
            valid_tags=[],
            valid_access=["open", "internal", "confidential", "personal"],
            write_client=write_client,
        )
        assert result.created, "expected a wiki page to be created"

        classify_client.messages.create.assert_called_once()
        write_client.messages.create.assert_called_once()
        assert classify_client is not write_client

    def test_no_write_client_falls_back_to_client_ac6(self, tmp_path: Path, content_reader) -> None:
        """AC6: every pre-athenaeum#841 caller only ever passed ``client=`` —
        omitting ``write_client`` must still serve BOTH tiers off the ONE
        client, byte-identical to before."""
        import json

        from athenaeum.librarian import process_one

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        raw = self._raw_file(tmp_path, content_reader=content_reader)

        client = MagicMock()
        client.messages.create.side_effect = [
            self._resp(
                json.dumps(
                    [
                        {
                            "name": "Priya Shah onboarding note",
                            "entity_type": "reference",
                            "tags": [],
                            "access": "internal",
                            "observations": "Discussed the new onboarding flow.",
                        }
                    ]
                )
            ),
            self._resp(
                "# Priya Shah onboarding note\n\nDiscussed the new onboarding flow.\n"
            ),
        ]

        result = process_one(
            raw,
            load_entity_index(wiki_root, reader=content_reader),
            wiki_root,
            client,
            valid_types=["reference", "person"],
            valid_tags=[],
            valid_access=["open", "internal", "confidential", "personal"],
        )
        assert result.created
        assert client.messages.create.call_count == 2


class TestProcessOneProseCompileScrub:
    """Issue athenaeum#2216: ``process_one`` is the one real caller of
    ``tiers.tier3_derive_actions`` on the SYNCHRONOUS transport. This proves
    the wiring is actually LIVE there — not merely present and exercised
    only via direct unit tests of the shared helpers — by driving the real
    entry point with a mocked tier-3 response that leaks a third-party
    address and checking the written page.
    """

    def test_create_scrubs_third_party_address_and_parks_it(
        self, tmp_path: Path, content_reader
    ) -> None:
        import json

        from athenaeum import pii_attribution
        from athenaeum.librarian import process_one

        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        raw_path = tmp_path / "raw" / "note.md"
        raw_path.parent.mkdir(parents=True, exist_ok=True)
        raw_path.write_text(
            "Talked with Priya Shah about the new onboarding flow.\n",
            encoding="utf-8",
        )
        raw = RawFile(
            path=raw_path,
            source="claude-session",
            timestamp="",
            uuid8="deadbeef",
            reader=content_reader,
        )

        classify_client = MagicMock()
        classify_client.messages.create.return_value = MagicMock(
            content=[
                MagicMock(
                    text=json.dumps(
                        [
                            {
                                "name": "Priya Shah onboarding note",
                                "entity_type": "reference",
                                "tags": [],
                                "access": "internal",
                                "observations": "Discussed the new onboarding flow.",
                            }
                        ]
                    )
                )
            ]
        )
        write_client = MagicMock()
        write_client.messages.create.return_value = MagicMock(
            content=[
                MagicMock(
                    text=(
                        "# Priya Shah onboarding note\n\nDiscussed the new "
                        "onboarding flow. Reach Dana at "
                        "dana.quill@example.org for details.\n"
                    )
                )
            ]
        )

        result = process_one(
            raw,
            load_entity_index(wiki_root, reader=content_reader),
            wiki_root,
            classify_client,
            valid_types=["reference", "person"],
            valid_tags=[],
            valid_access=["open", "internal", "confidential", "personal"],
            write_client=write_client,
        )

        assert result.created, "expected a wiki page to be created"
        entity = result.created[0]
        assert "dana.quill@example.org" not in entity.body

        # The write actually landed on disk scrubbed too, not just on the
        # in-memory WikiEntity.
        written = next((wiki_root).glob("*.md")).read_text(encoding="utf-8")
        assert "dana.quill@example.org" not in written

        # Nothing is lost (design §10.2): the removed token was parked.
        # contacts_surface_root needs the knowledge root (wiki_root.parent
        # here) — resolved the same way build_attribution_context does,
        # with no config override (default storage mapping).
        from athenaeum import pii as pii_module

        contacts_root = pii_module.contacts_surface_root(wiki_root.parent, None)
        suspects_dir = contacts_root / pii_attribution.ATTRIBUTION_SUSPECTS_DIRNAME
        assert list(suspects_dir.glob("*.md")), "expected the removed token to be parked"


# ---------------------------------------------------------------------------
# run() integration — mocked LLM, real filesystem + git
# ---------------------------------------------------------------------------


class TestRunIntegration:
    """End-to-end integration test for the run() pipeline.

    Uses a real tmp_path-based knowledge root with a real git repo,
    but mocks anthropic.Anthropic at the module level so no HTTP calls
    are made and no API key is needed.
    """

    def _seed_knowledge_root(self, tmp_path: Path) -> Path:
        """Create a minimal knowledge/ tree with .git, wiki/_schema, raw/sessions."""
        root = tmp_path / "knowledge"
        root.mkdir()

        wiki = root / "wiki"
        (wiki / "_schema").mkdir(parents=True)
        (wiki / "_schema" / "types.md").write_text(
            "# Types\n\n| Type |\n|------|\n| person |\n"
        )
        (wiki / "_schema" / "tags.md").write_text(
            "# Tags\n\n| Tag |\n|-----|\n| active |\n"
        )
        (wiki / "_schema" / "access-levels.md").write_text(
            "# Access\n\n| Level |\n|-------|\n| internal |\n"
        )

        sessions = root / "raw" / "sessions"
        sessions.mkdir(parents=True)
        (sessions / ".gitkeep").write_text("")

        subprocess.run(
            ["git", "init", "-q", "-b", "test-branch"],
            cwd=root,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=root,
            check=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test Runner"],
            cwd=root,
            check=True,
        )
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "seed"],
            cwd=root,
            check=True,
        )

        # Drop the raw intake file post-commit so it is an uncommitted
        # change when run() takes its pre-processing snapshot.
        (sessions / "20240410T120000Z-aabbccdd.md").write_text(
            "Met with Alice Zhang about product strategy. "
            "She leads product at Acme Corp.\n"
        )
        return root

    def test_max_api_calls_stops_processing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Issue #6: run() must stop processing when max_api_calls budget is exhausted."""
        import json
        import logging

        import anthropic as anthropic_mod

        from athenaeum.librarian import run

        root = self._seed_knowledge_root(tmp_path)
        sessions = root / "raw" / "sessions"

        # Add a second raw file so there are 2 to process
        (sessions / "20240410T130000Z-11223344.md").write_text(
            "Discussed innovation accounting methodology in detail.\n"
        )

        # Mock client that returns valid classification + creation responses
        classify_response = MagicMock()
        classify_response.content = [
            MagicMock(
                text=json.dumps(
                    [
                        {
                            "name": "Alice Zhang",
                            "entity_type": "company",
                            "tags": ["active"],
                            "access": "internal",
                            "observations": "Product leader.",
                        }
                    ]
                )
            )
        ]
        create_response = MagicMock()
        create_response.content = [MagicMock(text="# Alice Zhang\n\nProduct leader.")]

        mock_client = MagicMock()
        mock_client.messages.create.side_effect = [
            classify_response,
            create_response,
            # If budget is working, the second file should NOT be processed
            # and these would never be called
        ]
        monkeypatch.setattr(
            anthropic_mod,
            "Anthropic",
            lambda **kwargs: mock_client,
        )
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        caplog.set_level(logging.DEBUG, logger="athenaeum")

        # Set max_api_calls=2 — processing first file uses ~2 calls (1 classify + 1 create)
        # so the second file should be skipped
        run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
            max_api_calls=2,
        )

        assert any(
            "budget exhausted" in rec.message.lower()
            or "API call budget" in rec.message
            for rec in caplog.records
        ), "Expected budget exhaustion log message"

    def test_self_resolving_claim_flagged_before_reaching_classify(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Issue athenaeum#300 follow-up (athenaeum#304): a raw file embedding its own
        self-confirmation claim must reach Tier 2 classify with the
        deterministic warning prepended -- not the bare unflagged claim.
        """
        import json

        import anthropic as anthropic_mod

        from athenaeum.librarian import run

        root = self._seed_knowledge_root(tmp_path)
        sessions = root / "raw" / "sessions"
        (sessions / "20240410T120000Z-aabbccdd.md").write_text(
            "Kromatic is the primary venture. "
            "Human-confirmed (Tristan, 2026-07-02).\n"
        )

        classify_response = MagicMock()
        classify_response.content = [MagicMock(text=json.dumps([]))]

        mock_client = MagicMock()
        mock_client.messages.create.return_value = classify_response
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")

        run(raw_store=_store_over(root), wiki_store=_store_over(root), store=_store_over(root))

        call_args = mock_client.messages.create.call_args
        user_msg = call_args.kwargs["messages"][0]["content"]
        assert "UNVERIFIED SELF-CLAIM" in user_msg
        assert "Human-confirmed (Tristan, 2026-07-02)." in user_msg
        # Warning precedes the claim in the actual prompt sent to the LLM.
        assert user_msg.index("UNVERIFIED SELF-CLAIM") < user_msg.index(
            "Human-confirmed"
        )

    def test_max_retries_passed_to_client(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Issue #6: Anthropic client must be created with max_retries=3."""
        import anthropic as anthropic_mod

        from athenaeum.librarian import run

        root = self._seed_knowledge_root(tmp_path)

        captured_kwargs: dict = {}

        def mock_anthropic(**kwargs):
            captured_kwargs.update(kwargs)
            client = MagicMock()
            client.messages.create.return_value = MagicMock(
                content=[MagicMock(text="[]")]
            )
            return client

        monkeypatch.setattr(anthropic_mod, "Anthropic", mock_anthropic)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key")

        run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
        )

        assert captured_kwargs.get("max_retries") == 3

    def test_keeps_raw_on_llm_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """When the LLM fails, raw files must be preserved for retry."""
        import logging

        import anthropic as anthropic_mod

        from athenaeum.librarian import run

        root = self._seed_knowledge_root(tmp_path)
        raw_file = root / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md"
        assert raw_file.exists(), "test setup: raw file not seeded"

        # Patch anthropic.Anthropic to return a client that always raises
        failing_client = MagicMock()
        failing_client.messages.create.side_effect = anthropic_mod.APIError(
            message="Simulated server error",
            request=MagicMock(),
            body=None,
        )
        monkeypatch.setattr(
            anthropic_mod,
            "Anthropic",
            lambda **kwargs: failing_client,
        )
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")

        caplog.set_level(logging.DEBUG, logger="athenaeum")

        exit_code = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
        )

        # Contract 1: raw intake preserved for retry on next run
        assert raw_file.exists(), (
            "raw file was deleted despite LLM failure -- must keep raw files "
            "when an LLM call fails so the next run can retry."
        )

        # Contract 2: logged the failure through outer exception handler
        assert any(
            "Failed to process" in rec.message for rec in caplog.records
        ), "run() did not log the failure via its outer exception handler"

        # Contract 3: no wiki entity pages created
        wiki_entities = [
            p
            for p in (root / "wiki").rglob("*.md")
            if "_schema" not in p.parts and not p.name.startswith("_")
        ]
        assert (
            wiki_entities == []
        ), f"Wiki pages were created despite LLM failure: {wiki_entities}"

        # Contract 4: pre-processing git snapshot ran
        git_log = subprocess.run(
            ["git", "log", "--format=%s"],
            cwd=root,
            capture_output=True,
            text=True,
            check=True,
        )
        assert (
            "librarian: pre-processing snapshot" in git_log.stdout
        ), "pre-processing snapshot was not taken"

        # run() returns 1 when any files failed (partial failure)
        assert exit_code == 1

    def _write_oversized_entity(
        self, root: Path, uid: str = "bigbig01", *, fill: int = 20000
    ) -> str:
        """Drop an oversized (>flag) wiki entity page; return its filename."""
        name = f"{uid}-big-page.md"
        header = (
            "---\n"
            f"uid: {uid}\n"
            "type: person\n"
            "name: Big Page\n"
            "access: internal\n"
            "---\n\n"
            "# Big Page\n\n"
        )
        (root / "wiki" / name).write_text(header + "x" * fill)
        return name

    def test_flag_page_warns_nonfatally(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Issue athenaeum#310 / athenaeum#490 (slice A): run() surfaces a flagged page in the
        single aggregated oversized-pages WARNING (non-fatal). With one page
        over the flag, exactly one such WARNING names it."""
        import logging

        import anthropic as anthropic_mod

        from athenaeum.librarian import run

        root = self._seed_knowledge_root(tmp_path)
        page_name = self._write_oversized_entity(root)

        # Empty classification => trivial processing; run reaches the end block.
        mock_client = MagicMock()
        mock_client.messages.create.return_value = MagicMock(
            content=[MagicMock(text="[]")]
        )
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key")
        caplog.set_level(logging.WARNING, logger="athenaeum")

        exit_code = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
        )

        assert exit_code == 0
        flag_warnings = [
            rec
            for rec in caplog.records
            if "oversized wiki page" in rec.message and page_name in rec.message
        ]
        assert len(flag_warnings) == 1, (
            "expected exactly one oversized-page WARNING for the flagged page, "
            f"got {[r.message for r in caplog.records]}"
        )

    def test_multiple_oversized_pages_aggregate_to_single_line(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Issue athenaeum#490 (slice A) / athenaeum#310: with several pages over the flag,
        run() emits exactly ONE aggregated WARNING carrying the count and
        every page name — not one line per page (which buried a ~35-page
        corpus's log)."""
        import logging

        import anthropic as anthropic_mod

        from athenaeum.librarian import run

        root = self._seed_knowledge_root(tmp_path)
        page_a = self._write_oversized_entity(root, "aaaaaa01")
        page_b = self._write_oversized_entity(root, "bbbbbb02")
        page_c = self._write_oversized_entity(root, "cccccc03")

        mock_client = MagicMock()
        mock_client.messages.create.return_value = MagicMock(
            content=[MagicMock(text="[]")]
        )
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key")
        caplog.set_level(logging.WARNING, logger="athenaeum")

        exit_code = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
        )

        assert exit_code == 0
        oversized_lines = [
            rec.message
            for rec in caplog.records
            if "oversized wiki page" in rec.message
        ]
        assert len(oversized_lines) == 1, (
            "expected a SINGLE aggregated oversized-pages WARNING, got "
            f"{oversized_lines}"
        )
        line = oversized_lines[0]
        assert "3 over flag" in line
        for page in (page_a, page_b, page_c):
            assert page in line

    def test_pending_merge_revalidation_advisor_warns_dry_run(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Issue athenaeum#481: a run surfaces stale pending-merge proposals the current
        gate would retire with a WARNING naming the remedy — WITHOUT mutating
        the queue (the nightly advisor runs dry-run)."""
        import logging

        import anthropic as anthropic_mod

        from athenaeum.librarian import run
        from athenaeum.pending_merges import render_block

        root = self._seed_knowledge_root(tmp_path)
        over_cap = render_block(
            merge_target_name="merge-workflow-pattern",
            sources=[f"/k/src-{i}.md" for i in range(9)],  # over the cap of 5
            rationale="chained",
            draft_merged_body="draft",
            confidence=0.3,
            created_at="2026-06-20",
        )
        merges_path = root / "wiki" / "_pending_merges.md"
        merges_path.write_text(
            "# Pending Merges\n\n" + over_cap + "\n", encoding="utf-8"
        )
        before = merges_path.read_text(encoding="utf-8")

        mock_client = MagicMock()
        mock_client.messages.create.return_value = MagicMock(
            content=[MagicMock(text="[]")]
        )
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key")
        caplog.set_level(logging.WARNING, logger="athenaeum")

        exit_code = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
        )

        assert exit_code == 0
        advisor = [
            rec.message
            for rec in caplog.records
            if "pending-merge queue" in rec.message
        ]
        assert len(advisor) == 1
        assert "revalidate --apply" in advisor[0]
        # Advisor is dry-run: the sidecar is untouched.
        assert merges_path.read_text(encoding="utf-8") == before

    def test_page_size_scan_error_is_swallowed(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Issue athenaeum#310: a scan failure must never break a run (non-fatal degrade)."""
        import logging

        import anthropic as anthropic_mod

        import athenaeum.status as status_mod
        from athenaeum.librarian import run

        root = self._seed_knowledge_root(tmp_path)

        mock_client = MagicMock()
        mock_client.messages.create.return_value = MagicMock(
            content=[MagicMock(text="[]")]
        )
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-key")

        def _boom(*args, **kwargs):
            raise RuntimeError("scan blew up")

        # run() does a function-local import of the page-size walk, so
        # patching the attribute on the module is picked up at call time.
        # ``scan_page_backlog`` since athenaeum#2536 (``scan_page_sizes``
        # before it): the guardrail now takes BOTH the byte buckets it warns
        # on and the chars-based recompile backlog from that one walk, so it
        # is the single function whose failure this degrade path must
        # swallow.
        monkeypatch.setattr(status_mod, "scan_page_backlog", _boom)
        caplog.set_level(logging.WARNING, logger="athenaeum")

        exit_code = run(
            raw_store=_store_over(root),
            wiki_store=_store_over(root),
            store=_store_over(root),
        )

        # The run completes (does not raise, returns 0) and logs the degrade.
        assert exit_code == 0
        assert any(
            "page-size guardrail check failed" in rec.message for rec in caplog.records
        ), "expected non-fatal degrade warning when the scan raises"


# ---------------------------------------------------------------------------
# Module docstring model defaults reference the constants, not literals (athenaeum#686)
# ---------------------------------------------------------------------------


def test_module_docstring_references_model_constants_not_literals() -> None:
    """athenaeum#686: the librarian env-var docstring documents the Tier-2/Tier-3 model
    defaults by pointing at the DEFAULT_*_MODEL constants (the authority) rather
    than restating their values, so it cannot silently drift again — which is
    how it came to document `claude-sonnet-4-6` while `tiers.DEFAULT_WRITE_MODEL`
    shipped `claude-sonnet-5`.
    """
    import athenaeum.librarian as lib

    doc = lib.__doc__ or ""
    assert "config.DEFAULT_CLASSIFY_MODEL" in doc
    assert "tiers.DEFAULT_WRITE_MODEL" in doc
    # The drifted literal (and its classify sibling) are gone from the docstring.
    assert "claude-sonnet-4-6" not in doc
    assert "claude-haiku-4-5-20251001" not in doc


# ---------------------------------------------------------------------------
# Store-reference rename (athenaeum#3917): a converted root parameter takes a
# store, a path in the same position, or the old keyword, and runs on the
# directory the old parameter named.
# ---------------------------------------------------------------------------


class TestStoreArgument:
    def test_rebuild_index_same_for_store_and_path(self, store: object, tmp_path: Path) -> None:
        from athenaeum.librarian import rebuild_index

        wiki = tmp_path / "wiki"
        wiki.mkdir(exist_ok=True)
        (wiki / "a.md").write_text("---\nuid: a1\nname: Alpha\ntype: person\n---\n")
        outputs = []
        for call in (
            lambda: rebuild_index(store),
            lambda: rebuild_index(wiki),
        ):
            (wiki / "_index.md").unlink(missing_ok=True)
            call()
            outputs.append((wiki / "_index.md").read_text())
        assert all("[Alpha](a.md)" in text for text in outputs)
        assert len(set(outputs)) == 1

    def test_wiki_under_an_unmounted_directory_of_an_open_store(
        self, store: object, tmp_path: Path
    ) -> None:
        """A wiki at <root>/knowledge/wiki of a store open at <root> is its own directory."""
        from athenaeum.librarian import _load_quarantine_candidates, _raw_target_ref

        wiki = tmp_path / "knowledge" / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "_quarantine_candidates.json").write_text(
            '{"files": {"raw/x.md": {"violations": 2}}}'
        )
        assert _load_quarantine_candidates(wiki) == {"raw/x.md": {"violations": 2}}
        raw = tmp_path / "knowledge" / "raw"
        raw.mkdir()
        assert _raw_target_ref(raw, raw / "s" / "x.md") == "s/x.md"

    def test_wiki_and_raw_with_no_store_open(self, tmp_path: Path, store) -> None:
        from athenaeum.librarian import _load_quarantine_candidates, resolve_raw_targets

        assert _load_quarantine_candidates(store) == {}
        raw = tmp_path / "raw"
        (raw / "s").mkdir(parents=True)
        (raw / "s" / "x.md").write_text("x")
        expected = ([(raw / "s" / "x.md").resolve()], [])
        assert resolve_raw_targets(raw, ["s/*.md"]) == expected
        assert resolve_raw_targets(store=raw, targets=["s/*.md"]) == expected

    def test_raw_target_ref_degrades_on_a_refused_path(
        self, store: object, tmp_path: Path
    ) -> None:
        """A path the seam refuses gives the bare path, as any other failure there does."""
        from athenaeum.librarian import _raw_target_ref

        inside = tmp_path / "raw" / "deeper"
        assert _raw_target_ref(inside, tmp_path / "raw" / "x.md") == str(
            tmp_path / "raw" / "x.md"
        )

    def test_required_arguments_after_a_converted_one_stay_required(self) -> None:
        from athenaeum.librarian import resolve_raw_targets

        with pytest.raises(TypeError, match="'targets'"):
            resolve_raw_targets(store=Path("raw"))
