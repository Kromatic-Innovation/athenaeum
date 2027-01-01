# SPDX-License-Identifier: Apache-2.0
"""Tests for the drop ledger (issue athenaeum#2609): the drops module
itself, its two config resolvers, and the entity-loop integration that
writes to it.
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum.compile_file import process_one
from athenaeum.drops import (
    DROP_EXCERPT_MAX_CHARS,
    DROP_LEDGER_FILENAME,
    DROP_STAGE_CLASSIFY,
    DROP_STAGE_OTHER,
    count_for_run,
    find_drop,
    iter_drops,
    latest_run_id,
    quarantine_name,
    quarantine_raw_file,
    record_drop,
    restore_drop,
    safe_excerpt,
)
from athenaeum.intake_settings import (
    VALID_DROP_ACTIONS,
    resolve_drop_action,
    resolve_drop_log,
)
from athenaeum.models import RawFile
from athenaeum.storage import (
    facade_for,
    load_config,
    open_facade,
    purge_undo,
    read_undo,
)
from athenaeum.storage.facade import StorageFacade, open_store
from tests.storage.facade_support import facade
from tests.store_support import wiki_index
from tests.test_relevance_classify import _close_stores, _store_at  # noqa: F401  (autouse fixture)


@pytest.fixture
def store(tmp_path: Path) -> StorageFacade:
    """The install's store (athenaeum#3661: the drop ledger and quarantine live in it)."""
    return facade(tmp_path)


# ---------------------------------------------------------------------------
# safe_excerpt: PII/excluded-field routing reuse
# ---------------------------------------------------------------------------


class TestSafeExcerpt:
    def test_truncates_to_cap(self) -> None:
        text = "x" * 1000
        excerpt = safe_excerpt(text, max_chars=50)
        assert len(excerpt) == 50

    def test_strips_whitespace_before_capping(self) -> None:
        assert safe_excerpt("   hello world   ", max_chars=50) == "hello world"

    def test_masks_inline_email(self) -> None:
        """AC: no excluded value lands in the drop ledger — a contact
        address is masked via the SAME detector/masker pair
        athenaeum.pii already uses elsewhere (mask_contact_address)."""
        text = "Reach Alex at alex.chen@example.org for details."
        excerpt = safe_excerpt(text)
        assert "alex.chen@example.org" not in excerpt
        assert "a***@example.org" in excerpt

    def test_masks_inline_phone(self) -> None:
        text = "Call +1 (415) 555-0132 tomorrow."
        excerpt = safe_excerpt(text)
        assert "415) 555-0132" not in excerpt

    def test_service_address_left_alone(self) -> None:
        text = "clone via git@github.com:org/repo.git"
        excerpt = safe_excerpt(text)
        assert "git@github.com" in excerpt


# ---------------------------------------------------------------------------
# record_drop / iter_drops / find_drop / count_for_run / latest_run_id
# ---------------------------------------------------------------------------


class TestDropLedger:
    def test_record_and_read_back(self, tmp_path: Path, store: StorageFacade) -> None:
        rec = record_drop(
            store,
            raw_ref="sessions/20260101T000000Z-aaaaaaaa.md",
            content="nothing worth a page here",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        assert rec.raw_ref == "sessions/20260101T000000Z-aaaaaaaa.md"
        assert rec.stage == DROP_STAGE_CLASSIFY
        assert store.ledgers.meta(DROP_LEDGER_FILENAME) is not None

        rows = iter_drops(store)
        assert len(rows) == 1
        assert rows[0].raw_ref == rec.raw_ref
        assert rows[0].excerpt == "nothing worth a page here"

    def test_iter_drops_empty_when_no_ledger(self, tmp_path: Path, store: StorageFacade) -> None:
        assert iter_drops(store) == []

    def test_iter_drops_tolerates_torn_line(self, tmp_path: Path, store: StorageFacade) -> None:
        record_drop(
            store,
            raw_ref="sessions/a.md",
            content="one",
            stage=DROP_STAGE_OTHER,
            reason="T1 old format: x",
            run_id="run-1",
        )
        # A torn/malformed trailing line.
        store.ledgers.append(DROP_LEDGER_FILENAME, b'{"raw_ref": "broken,\n')
        rows = iter_drops(store)
        assert len(rows) == 1

    def test_find_drop_returns_most_recent(self, tmp_path: Path, store: StorageFacade) -> None:
        record_drop(
            store,
            raw_ref="sessions/a.md",
            content="first",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        record_drop(
            store,
            raw_ref="sessions/a.md",
            content="second",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-2",
        )
        found = find_drop(store, "sessions/a.md")
        assert found is not None
        assert found.excerpt == "second"

    def test_find_drop_none_when_never_dropped(self, tmp_path: Path, store: StorageFacade) -> None:
        assert find_drop(store, "sessions/never.md") is None

    def test_count_for_run_and_latest_run_id(self, tmp_path: Path, store: StorageFacade) -> None:
        record_drop(
            store,
            raw_ref="a.md",
            content="x",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        record_drop(
            store,
            raw_ref="b.md",
            content="y",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        record_drop(
            store,
            raw_ref="c.md",
            content="z",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-2",
        )
        assert count_for_run(store, "run-1") == 2
        assert count_for_run(store, "run-2") == 1
        assert latest_run_id(store) == "run-2"

    def test_record_drop_rejects_unknown_stage(self, tmp_path: Path, store: StorageFacade) -> None:
        with pytest.raises(ValueError):
            record_drop(
                store,
                raw_ref="a.md",
                content="x",
                stage="bogus-stage",
                reason=None,
                run_id="run-1",
            )

    def test_record_drop_excludes_pii_from_excerpt(
        self, tmp_path: Path, store: StorageFacade
    ) -> None:
        """AC: a test proving an excluded field does not appear in the
        drop ledger."""
        record_drop(
            store,
            raw_ref="sessions/a.md",
            content="Contact is priya.k@example.com for follow-up.",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        raw_ledger_text = store.ledgers.read(DROP_LEDGER_FILENAME).decode("utf-8")
        assert "priya.k@example.com" not in raw_ledger_text
        assert "[sensitive:contact-details:" in raw_ledger_text


# ---------------------------------------------------------------------------
# quarantine_raw_file / restore_drop
# ---------------------------------------------------------------------------


class TestQuarantineAndRestore:
    def _raw_file(self, tmp_path: Path, content: str, content_reader) -> RawFile:
        raw_root = tmp_path / "knowledge" / "raw"
        (raw_root / "sessions").mkdir(parents=True)
        path = raw_root / "sessions" / "20260101T000000Z-aaaaaaaa.md"
        path.write_text(content, encoding="utf-8")
        return RawFile(
            path=path,
            source="sessions",
            timestamp="20260101T000000Z",
            uuid8="aaaaaaaa",
            reader=content_reader,
        )

    def test_quarantine_undo_copy_moves_file(
        self, tmp_path: Path, store: StorageFacade, content_reader
    ) -> None:
        raw = self._raw_file(tmp_path, "dropped content", content_reader=content_reader)
        original_path = raw.path
        undo_id = quarantine_raw_file(store, raw, cache_dir=tmp_path / "cache")
        assert not original_path.exists()
        # The recoverable copy is in the shared undo area, not in the store.
        assert (tmp_path / "cache" / "undo" / f"{undo_id}.undo").is_file()
        assert store.quarantine.meta(quarantine_name(raw.ref)) is None
        assert not (tmp_path / "knowledge" / "wiki" / "_quarantine" / "drop-quarantine").exists()
        assert read_undo(undo_id, cache_dir=tmp_path / "cache") == b"dropped content"

    def test_quarantined_undo_copies_are_private(
        self, tmp_path: Path, store: StorageFacade, content_reader
    ) -> None:
        raw = self._raw_file(tmp_path, "secret-ish", content_reader=content_reader)
        undo_id = quarantine_raw_file(store, raw, cache_dir=tmp_path / "cache")
        held = tmp_path / "cache" / "undo" / f"{undo_id}.undo"
        assert held.stat().st_mode & 0o777 == 0o600

    def test_quarantine_undo_copy_failure_keeps_the_raw_file(
        self,
        tmp_path: Path,
        store: StorageFacade,
        content_reader,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import athenaeum.storage as storage_mod

        def _refuse(*_a: object, **_k: object) -> str:
            raise OSError("undo area is read-only")

        monkeypatch.setattr(storage_mod, "put_undo_for_path", _refuse)
        raw = self._raw_file(tmp_path, "keep me", content_reader=content_reader)
        with pytest.raises(OSError, match="read-only"):
            quarantine_raw_file(store, raw, cache_dir=tmp_path / "cache")
        assert raw.path.read_text(encoding="utf-8") == "keep me"

    @pytest.mark.parametrize("kind", ["git", "synced-folder", "plain-directory"])
    def test_quarantine_undo_restores_on_every_store_kind(
        self, tmp_path: Path, kind: str, content_reader
    ) -> None:
        """One undo copy and one restore, the same on a git store, a synced folder
        (history declared none) and a plain directory."""
        root = tmp_path / "knowledge"
        cache = tmp_path / "cache"
        config = {"storage": {"history": "none"}} if kind == "synced-folder" else {}
        if kind == "git":
            root.mkdir()
            subprocess.run(["git", "init", "-q", "-b", "develop", str(root)], check=True)
        full = "B" * 900
        raw = self._raw_file(tmp_path, full, content_reader=content_reader)
        kind_store = open_store(config, root, create=True, cache_dir=cache)
        record_drop(
            kind_store,
            raw_ref=raw.ref,
            content=full,
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        quarantine_raw_file(kind_store, raw, cache_dir=cache)
        assert not raw.path.exists()

        dest = restore_drop(kind_store, raw.ref, cache_dir=cache)
        assert dest.read_text(encoding="utf-8") == full  # not the 500-char excerpt

    def test_restore_normalises_line_endings_and_follows_the_umask(
        self, tmp_path: Path, store: StorageFacade, content_reader
    ) -> None:
        import os

        raw = self._raw_file(tmp_path, "x", content_reader=content_reader)
        raw.path.write_bytes(b"one\r\ntwo\rthree\n")
        record_drop(
            store,
            raw_ref=raw.ref,
            content="x",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        quarantine_raw_file(store, raw, cache_dir=tmp_path / "cache")
        old = os.umask(0o027)
        try:
            dest = restore_drop(store, raw.ref, cache_dir=tmp_path / "cache")
        finally:
            os.umask(old)
        assert dest.read_bytes() == b"one\ntwo\nthree\n"
        assert dest.stat().st_mode & 0o777 == 0o640

    def test_restore_raises_when_never_dropped(self, tmp_path: Path, store: StorageFacade) -> None:
        with pytest.raises(LookupError):
            restore_drop(store, "sessions/none.md")

    def test_restore_from_undo_copy_recovers_full_content(
        self, tmp_path: Path, store: StorageFacade, content_reader
    ) -> None:
        """Restore re-queues the dropped file's content as raw intake —
        when quarantined, the FULL original content (not the capped
        excerpt) is what gets re-queued."""
        raw_root = tmp_path / "knowledge" / "raw"
        full_content = "A" * 900  # exceeds DROP_EXCERPT_MAX_CHARS (500)
        raw = self._raw_file(tmp_path, full_content, content_reader=content_reader)
        record_drop(
            store,
            raw_ref=raw.ref,
            content=full_content,
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        quarantine_raw_file(store, raw, cache_dir=tmp_path / "cache")

        dest = restore_drop(store, raw.ref, cache_dir=tmp_path / "cache")
        assert dest.parent == raw_root / "sessions"
        assert dest.name != raw.path.name  # a fresh re-queue, not an undelete
        assert dest.read_text(encoding="utf-8") == full_content

    def test_restore_after_the_window_falls_back_to_the_ledger_excerpt(
        self, tmp_path: Path, store: StorageFacade, content_reader
    ) -> None:
        full_content = "C" * 900
        raw = self._raw_file(tmp_path, full_content, content_reader=content_reader)
        record_drop(
            store,
            raw_ref=raw.ref,
            content=full_content,
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        quarantine_raw_file(store, raw, cache_dir=tmp_path / "cache")
        purge_undo(None, window_days=1, cache_dir=tmp_path / "cache", now=time.time() + 8 * 86400)

        dest = restore_drop(store, raw.ref, cache_dir=tmp_path / "cache")
        assert dest.read_text(encoding="utf-8") == "C" * DROP_EXCERPT_MAX_CHARS

    def test_restore_reads_a_file_an_earlier_release_quarantined_in_the_store(
        self, tmp_path: Path, store: StorageFacade
    ) -> None:
        """athenaeum#3661 wrote the quarantine into the store; it stays recoverable (a
        read-only fallback) and is consumed on restore, as it always was."""
        ref = "sessions/20260101T000000Z-cccccccc.md"
        record_drop(
            store, raw_ref=ref, content="short", stage=DROP_STAGE_CLASSIFY, reason=None,
            run_id="run-1",
        )
        store.quarantine.put(quarantine_name(ref), b"the older quarantined bytes")

        dest = restore_drop(store, ref, cache_dir=tmp_path / "cache")
        assert dest.read_text(encoding="utf-8") == "the older quarantined bytes"
        assert store.quarantine.meta(quarantine_name(ref)) is None

    def test_restore_from_ledger_excerpt_when_deleted(
        self, tmp_path: Path, store: StorageFacade
    ) -> None:
        """Default (delete) disposition: only the ledger's own excerpt
        survives, and restore re-queues exactly that."""
        record_drop(
            store,
            raw_ref="sessions/20260101T000000Z-bbbbbbbb.md",
            content="short dropped note",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
        )
        dest = restore_drop(store, "sessions/20260101T000000Z-bbbbbbbb.md")
        assert dest.read_text(encoding="utf-8") == "short dropped note"


# ---------------------------------------------------------------------------
# resolve_drop_log / resolve_drop_action
# ---------------------------------------------------------------------------


class TestResolveDropLog:
    def test_default_true(self) -> None:
        assert resolve_drop_log(None) is True

    def test_yaml_false(self) -> None:
        assert resolve_drop_log({"librarian": {"drop_log": False}}) is False

    def test_env_overrides_yaml(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_DROP_LOG", "0")
        assert resolve_drop_log({"librarian": {"drop_log": True}}) is False

    def test_env_truthy_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_DROP_LOG", "yes-please")
        assert resolve_drop_log(None) is True


class TestResolveDropAction:
    def test_default_delete(self) -> None:
        assert resolve_drop_action(None) == "delete"

    def test_yaml_quarantine(self) -> None:
        assert resolve_drop_action({"librarian": {"drop_action": "quarantine"}}) == "quarantine"

    def test_invalid_value_raises(self) -> None:
        with pytest.raises(ValueError):
            resolve_drop_action({"librarian": {"drop_action": "nope"}})

    def test_valid_actions_tuple(self) -> None:
        assert set(VALID_DROP_ACTIONS) == {"delete", "quarantine"}


# ---------------------------------------------------------------------------
# handled_no_op: a deterministic Tier-0 step that positively handled a raw
# file's content without growing created/updated must NOT be mistaken for a
# drop (Seer review on PR athenaeum#2639, Finding 1). Each test below drives
# `process_one` directly through the real Tier-0 function (never a stub),
# reusing the exact fixture shape its own sibling test module already
# exercises for the underlying tier0_* function, and asserts the entity
# loop's actual drop-exemption signal (`result.handled_no_op`) is set.
# ---------------------------------------------------------------------------


class TestHandledNoOpIsNotADrop:
    def _assert_no_entity_change_and_llm_untouched(self, result, client) -> None:
        client.messages.create.assert_not_called()
        assert result.created == []
        assert result.updated == []

    def test_handle_upsert_no_delta_sets_handled_no_op(
        self, tmp_path: Path, store: StorageFacade, content_reader
    ) -> None:
        """Mirrors tests/test_librarian.py::TestTier0HandleUpsert::test_reseed_no_delta_is_noop,
        driven through process_one instead of tier0_handle_upsert directly."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        page = wiki / "company-x-x.md"
        page.write_text(
            "---\nuid: company-x\ntype: company\nname: X\naccess: internal\n"
            "domains:\n  - x.example\n---\n\n# X\n\nBody.\n",
            encoding="utf-8",
        )
        raw_dir = tmp_path / "raw" / "contact-wiki"
        raw_dir.mkdir(parents=True)
        raw_path = raw_dir / "seed.md"
        raw_path.write_text(
            "---\nuid: company-x\ntype: company\nname: X\n"
            "domains:\n  - x.example\n---\n\n# X\n\nseed\n",
            encoding="utf-8",
        )
        raw = RawFile(
            path=raw_path, source="contact-wiki", timestamp="", uuid8="", reader=content_reader
        )
        client = MagicMock()
        client.messages.create.side_effect = AssertionError("must not reach the LLM tiers")

        result = process_one(
            raw,
            wiki_index(wiki, reader=content_reader),
            store,
            client,
            valid_types=["company"],
            valid_tags=[],
            valid_access=["open", "internal", "confidential", "personal"],
        )
        self._assert_no_entity_change_and_llm_untouched(result, client)
        assert result.handled_no_op is True

    def test_bounce_mark_sets_handled_no_op(
        self, tmp_path: Path, store: StorageFacade, content_reader
    ) -> None:
        """Mirrors tests/test_bounce_mark.py::TestProcessOneShortCircuits::
        test_llm_client_never_called."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        raw_dir = tmp_path / "raw" / "voltaire-bounce-relay"
        raw_dir.mkdir(parents=True)
        raw_path = raw_dir / "note.md"
        raw_path.write_text(
            "---\nobserved_at: 2026-08-05\nsource: script:voltaire-bounce-relay\n---\n\n"
            "Alex's address alex@example.org hard-bounced. "
            "Diagnostic: 550 5.1.1 user unknown.\n",
            encoding="utf-8",
        )
        raw = RawFile(
            path=raw_path,
            source="voltaire-bounce-relay",
            timestamp="",
            uuid8="",
            reader=content_reader,
        )
        client = MagicMock()
        client.messages.create.side_effect = AssertionError("must not reach the LLM tiers")

        result = process_one(
            raw,
            wiki_index(wiki, reader=content_reader),
            store,
            client,
            valid_types=["person", "company"],
            valid_tags=[],
            valid_access=["open", "internal", "confidential", "personal"],
            config={"storage": {"mapping": {"pii": "excluded"}}},
        )
        self._assert_no_entity_change_and_llm_untouched(result, client)
        assert result.handled_no_op is True

    def test_bounce_verdict_mark_no_op_sets_handled_no_op(
        self, tmp_path: Path, store: StorageFacade, content_reader
    ) -> None:
        """Companion to tests/test_bounce_verdict_mark.py — that file covers
        the CHANGED=True stamp; this covers the idempotent no-op (the page
        already carries a `bounced:` value), which it does not test."""
        from tests.test_bounce_verdict_mark import _BARE_550_NOTE

        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        page = wiki / "aaaa1111-someone-example-com.md"
        page.write_text(
            "---\nuid: aaaa1111\ntype: person\nname: someone@example.com\n"
            "memory_class: entity\naccess: personal\n"
            "created: '2026-08-20'\nupdated: '2026-08-20'\n"
            "bounced: 'prior verdict'\n---\n\n# someone@example.com\n\nBody.\n",
            encoding="utf-8",
        )
        raw_dir = tmp_path / "raw" / "voltaire-bounce-relay"
        raw_dir.mkdir(parents=True)
        raw_path = raw_dir / "note.md"
        raw_path.write_text(_BARE_550_NOTE, encoding="utf-8")
        raw = RawFile(
            path=raw_path,
            source="voltaire-bounce-relay",
            timestamp="",
            uuid8="",
            reader=content_reader,
        )
        client = MagicMock()
        client.messages.create.side_effect = AssertionError("must not reach the LLM tiers")

        result = process_one(
            raw,
            wiki_index(wiki, reader=content_reader),
            store,
            client,
            valid_types=["person", "company"],
            valid_tags=[],
            valid_access=["open", "internal", "confidential", "personal"],
        )
        self._assert_no_entity_change_and_llm_untouched(result, client)
        assert result.handled_no_op is True
        # Prior verdict is untouched, never clobbered.
        assert "prior verdict" in page.read_text(encoding="utf-8")

    def test_do_not_email_mark_no_op_sets_handled_no_op(
        self, tmp_path: Path, store: StorageFacade, content_reader
    ) -> None:
        """Companion to tests/test_do_not_email_mark.py — that file covers
        the CHANGED=True stamp; this covers the idempotent no-op (the page
        already has do_not_email: true), which it does not test."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        page = wiki / "aaaa1111-someone-example-com.md"
        page.write_text(
            "---\nuid: aaaa1111\ntype: person\nname: someone@example.com\n"
            "memory_class: entity\naccess: personal\n"
            "created: '2026-08-20'\nupdated: '2026-08-20'\n"
            "do_not_email: true\n---\n\n# someone@example.com\n\nBody.\n",
            encoding="utf-8",
        )
        raw_dir = tmp_path / "raw" / "producer"
        raw_dir.mkdir(parents=True)
        raw_path = raw_dir / "note.md"
        raw_path.write_text(
            "---\nobserved_at: 2026-08-25\nsource: test\n---\n\n"
            "Do not email someone@example.com. Operator-directed opt-out.\n",
            encoding="utf-8",
        )
        raw = RawFile(
            path=raw_path, source="producer", timestamp="", uuid8="", reader=content_reader
        )
        client = MagicMock()
        client.messages.create.side_effect = AssertionError("must not reach the LLM tiers")

        result = process_one(
            raw,
            wiki_index(wiki, reader=content_reader),
            store,
            client,
            valid_types=["person", "company"],
            valid_tags=[],
            valid_access=["open", "internal", "confidential", "personal"],
        )
        self._assert_no_entity_change_and_llm_untouched(result, client)
        assert result.handled_no_op is True


# ---------------------------------------------------------------------------
# Entity-loop integration (mirrors tests/test_librarian.py::TestRunIntegration)
# ---------------------------------------------------------------------------


class TestEntityLoopIntegration:
    def _seed_knowledge_root(self, tmp_path: Path, raw_text: str) -> Path:
        root = tmp_path / "knowledge"
        root.mkdir()
        wiki = root / "wiki"
        (wiki / "_schema").mkdir(parents=True)
        (wiki / "_schema" / "types.md").write_text("# Types\n\n| Type |\n|------|\n| person |\n")
        (wiki / "_schema" / "tags.md").write_text("# Tags\n\n| Tag |\n|-----|\n| active |\n")
        (wiki / "_schema" / "access-levels.md").write_text(
            "# Access\n\n| Level |\n|-------|\n| internal |\n"
        )
        sessions = root / "raw" / "sessions"
        sessions.mkdir(parents=True)
        (sessions / ".gitkeep").write_text("")

        subprocess.run(["git", "init", "-q", "-b", "test-branch"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
        subprocess.run(["git", "config", "user.name", "Test Runner"], cwd=root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)

        (sessions / "20260410T120000Z-aabbccdd.md").write_text(raw_text)
        return root

    def _run_with_classify_response(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        raw_text: str,
        classify_entities: list,
        cache_dir: Path,
        extra_env: dict | None = None,
        exit_code: int = 0,
    ) -> Path:
        import anthropic as anthropic_mod

        from athenaeum.librarian import run

        root = self._seed_knowledge_root(tmp_path, raw_text)

        classify_response = MagicMock()
        classify_response.content = [MagicMock(text=json.dumps(classify_entities))]
        create_response = MagicMock()
        create_response.content = [MagicMock(text="# Someone\n\nA fact.")]

        mock_client = MagicMock()
        if classify_entities:
            mock_client.messages.create.side_effect = [classify_response, create_response]
        else:
            mock_client.messages.create.return_value = classify_response
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))
        for key, value in (extra_env or {}).items():
            monkeypatch.setenv(key, value)

        held = _store_at(root)
        assert run(held) == exit_code
        return root

    def test_classify_empty_writes_drop_row_and_deletes_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache_dir = tmp_path / "cache"
        root = self._run_with_classify_response(
            tmp_path,
            monkeypatch,
            "An invented personal preference nobody asked to keep.\n",
            classify_entities=[],
            cache_dir=cache_dir,
        )
        raw_path = root / "raw" / "sessions" / "20260410T120000Z-aabbccdd.md"
        assert not raw_path.exists(), "default disposition is delete"

        # athenaeum#3661: the row is in the store, and nothing went to the cache dir.
        rows = iter_drops(facade_for(root))
        assert (root / "wiki" / DROP_LEDGER_FILENAME).exists()
        assert not (cache_dir / DROP_LEDGER_FILENAME).exists()
        assert len(rows) == 1
        assert rows[0].stage == DROP_STAGE_CLASSIFY
        assert rows[0].raw_ref == "sessions/20260410T120000Z-aabbccdd.md"

    def test_create_path_writes_no_drop_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cache_dir = tmp_path / "cache"
        root = self._run_with_classify_response(
            tmp_path,
            monkeypatch,
            "Met with Priya Nair about the roadmap.\n",
            classify_entities=[
                {
                    "name": "Priya Nair",
                    "entity_type": "person",
                    "tags": ["active"],
                    "access": "internal",
                    "observations": "Discussed the roadmap.",
                }
            ],
            cache_dir=cache_dir,
        )
        assert iter_drops(facade_for(root)) == []

    def test_drop_log_disabled_writes_no_rows_and_summary_says_disabled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog
    ) -> None:
        import logging

        cache_dir = tmp_path / "cache"
        caplog.set_level(logging.INFO, logger="athenaeum")
        root = self._run_with_classify_response(
            tmp_path,
            monkeypatch,
            "Another invented preference.\n",
            classify_entities=[],
            cache_dir=cache_dir,
            extra_env={"ATHENAEUM_DROP_LOG": "0"},
        )
        assert iter_drops(facade_for(root)) == []
        assert any(
            "drops=disabled" in rec.message
            for rec in caplog.records
            if "librarian-run-summary" in rec.message
        ), "expected the entity-phase run-summary segment to render drops=disabled"

    def test_quarantine_action_keeps_file_on_disk(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anthropic as anthropic_mod

        from athenaeum.intake_settings import resolve_drop_action
        from athenaeum.librarian import run

        cache_dir = tmp_path / "cache"
        root = self._seed_knowledge_root(tmp_path, "Nothing worth keeping here.\n")
        (root / "athenaeum.yaml").write_text("librarian:\n  drop_action: quarantine\n")

        classify_response = MagicMock()
        classify_response.content = [MagicMock(text=json.dumps([]))]
        mock_client = MagicMock()
        mock_client.messages.create.return_value = classify_response
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))

        from athenaeum.storage import load_config

        cfg = load_config(root)
        assert resolve_drop_action(cfg) == "quarantine"

        held = _store_at(root)
        run(held)

        raw_path = root / "raw" / "sessions" / "20260410T120000Z-aabbccdd.md"
        assert not raw_path.exists()
        # athenaeum#3618: the recoverable copy is in the shared undo area, under the
        # cache dir; nothing is written to the store's quarantine or the old cache path.
        name = quarantine_name("sessions/20260410T120000Z-aabbccdd.md")
        assert facade_for(root).quarantine.meta(name) is None
        assert not (root / "wiki" / "_quarantine" / name).exists()
        assert not (cache_dir / "drop-quarantine").exists()
        assert not (cache_dir / DROP_LEDGER_FILENAME).exists()
        entries = sorted((cache_dir / "undo").glob("*.undo"))
        assert len(entries) == 1
        assert entries[0].read_bytes().endswith(b"\nNothing worth keeping here.\n")

    def test_quarantine_failure_leaves_no_lying_ledger_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Seer review on PR athenaeum#2639, Finding 2 (ordering half): when
        the on-disk quarantine move fails for ANY reason (simulated here by
        making quarantine_raw_file raise unconditionally -- e.g. the
        destination disk is full, which shutil.move's own cross-device
        fallback cannot route around either), the drop ledger must NOT have
        already recorded a quarantine that never happened. Proves the
        entity loop disposes BEFORE it records, not after."""
        import anthropic as anthropic_mod

        import athenaeum.drops as drops_module
        from athenaeum.librarian import run

        cache_dir = tmp_path / "cache"
        root = self._seed_knowledge_root(tmp_path, "Nothing worth keeping here.\n")
        (root / "athenaeum.yaml").write_text("librarian:\n  drop_action: quarantine\n")

        classify_response = MagicMock()
        classify_response.content = [MagicMock(text=json.dumps([]))]
        mock_client = MagicMock()
        mock_client.messages.create.return_value = classify_response
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache_dir))

        def _quarantine_always_fails(store: object, raw: object, **_kw: object) -> str:
            raise OSError("simulated: destination disk full")

        monkeypatch.setattr(drops_module, "quarantine_raw_file", _quarantine_always_fails)

        raw_path = root / "raw" / "sessions" / "20260410T120000Z-aabbccdd.md"
        held = _store_at(root)
        assert run(held) == 1  # that note failed, the run did not stop (athenaeum#4562)

        # The raw file was never touched -- disposal failed before anything
        # else happened to it.
        assert raw_path.exists()
        assert raw_path.read_text(encoding="utf-8") == "Nothing worth keeping here.\n"
        # And, the point of this test: no ledger row claims a quarantine
        # that never happened. Either the ledger file was never created, or
        # (equally acceptable) it exists but holds no row for this ref.
        target_ref = "sessions/20260410T120000Z-aabbccdd.md"
        rows = [r for r in iter_drops(facade_for(root)) if r.raw_ref == target_ref]
        assert rows == []

    def test_a_refused_drop_row_keeps_the_deleted_raw(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#3661: under the default delete disposition the raw is unlinked
        only after its drop row is written, so a row the store refuses (screening)
        never leaves the drop with neither the file nor a record."""
        import athenaeum.drops as drops_module

        def _refused(*args: object, **kwargs: object) -> None:
            raise RuntimeError("simulated: the store refused the row")

        monkeypatch.setattr(drops_module, "record_drop", _refused)
        # That note failed, and the run did not stop (athenaeum#4581).
        self._run_with_classify_response(
            tmp_path,
            monkeypatch,
            "Nothing worth keeping here.\n",
            classify_entities=[],
            cache_dir=tmp_path / "cache",
            exit_code=1,
        )
        raw_path = tmp_path / "knowledge" / "raw" / "sessions" / "20260410T120000Z-aabbccdd.md"
        assert raw_path.read_text(encoding="utf-8") == "Nothing worth keeping here.\n"


class TestRestoreIgnoresLaterUnrelatedUndoEntries:
    """athenaeum#3618: ``restore_drop`` must not re-queue a later removal's bytes."""

    def test_a_later_entry_for_the_same_ref_is_not_restored(
        self, tmp_path: Path, store: StorageFacade
    ) -> None:
        from datetime import datetime, timezone

        from athenaeum.storage import put_undo

        raw_root = tmp_path / "knowledge" / "raw"
        (raw_root / "sessions").mkdir(parents=True)
        path = raw_root / "sessions" / "20260101T000000Z-aaaaaaaa.md"
        ref = store.ref_for_path(str(path))
        cache = tmp_path / "cache"
        dropped_at = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

        path.write_bytes(b"the dropped bytes")
        put_undo(store, ref, cache_dir=cache, now=dropped_at.timestamp() - 0.5)
        record_drop(
            store,
            raw_ref="sessions/" + path.name,
            content="the dropped bytes",
            stage=DROP_STAGE_CLASSIFY,
            reason=None,
            run_id="run-1",
            now=dropped_at,
        )
        # A later raw with the same source and name is retired by another site.
        path.write_bytes(b"a different, later file")
        put_undo(store, ref, cache_dir=cache, now=dropped_at.timestamp() + 3600)

        dest = restore_drop(store, "sessions/" + path.name, cache_dir=cache)
        assert dest.read_bytes() == b"the dropped bytes"


@pytest.mark.parametrize("cleared", [False, True])
def test_the_excerpt_of_a_drop_follows_the_privacy_rules(tmp_path: Path, cleared: bool) -> None:
    root = tmp_path / "knowledge"
    (root / "wiki").mkdir(parents=True)
    (root / "athenaeum.yaml").write_text("storage: {history: none}\n")
    street = "12 Harbour Road"
    if cleared:
        (root / "wiki" / "_pii-allowlist.yml").write_text(
            f"- value: {street}\n  reason: the office\n"
        )
    store = open_facade(load_config(root), root, create=True)

    row = record_drop(
        store,
        raw_ref="sessions/a.md",
        content=f"Ann lives at {street} today.",
        stage="classify",
        reason=f"no page for {street}",
        run_id="r",
    )

    assert (street in row.excerpt) is cleared and (street in str(row.reason)) is cleared
