# SPDX-License-Identifier: Apache-2.0
"""Tests for the deterministic decay sweep (issue athenaeum#904, AC6/AC7;
issue athenaeum#969, AC1 sweep ledger).

Mirrors ``tests/test_auto_memory_prune.py``'s structure closely — same
dry-run-report / apply split, same git-recoverability assertions — since
``athenaeum.decay_sweep`` deliberately follows that module's precedent.

Acceptance:
  - ``build_sweep_report`` finds exactly the EXPIRED ``bucket: daily`` pages
    (AC6) and leaves ``weekly``/``durable``/unbucketed/not-yet-expired pages
    alone;
  - ``apply_sweep`` archives ONLY the listed pages, after an undo copy of each
    (athenaeum#3618), via a two-commit git sequence on a git store and with
    no commit on a store without one (AC6/AC7);
  - archived pages remain recoverable from git history (AC7) and, within the
    window, from the shared undo area on every medium;
  - the sweep makes zero LLM calls, structurally (no ``client``/model
    parameter anywhere in this module's public signatures);
  - every archived page gets exactly one durable sweep-ledger record, the
    ledger write happens BEFORE ``git rm``, and a ledger-write failure
    refuses the archival entirely (issue athenaeum#969, AC1).
"""

from __future__ import annotations

import inspect
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from athenaeum.config import resolve_cache_dir
from athenaeum.decay_sweep import (
    SWEEP_LEDGER_FILENAME,
    SweepLedgerRecord,
    apply_sweep,
    build_sweep_report,
    discover_daily_bucket_pages,
    read_sweep_ledger,
    write_sweep_ledger,
)
from athenaeum.request_context import Caller, acting_as
from athenaeum.storage import facade_for, find_undo, restore_undo


def _root_store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    return facade_for(root)


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)



def _ledger(knowledge_root: Path) -> list[dict[str, object]]:
    """The sweep ledger of *knowledge_root*'s store (athenaeum#3662)."""
    return read_sweep_ledger(facade_for(knowledge_root))


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True
    )


def _git_init(root: Path) -> None:
    _git(root, "init", "-b", "develop")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Decay Sweep Test")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "initial: seed wiki")


def _page(*, name: str, bucket: str | None, valid_until: str | None, body: str) -> str:
    lines = ["---", f"name: {name}", "type: feedback"]
    if bucket is not None:
        lines.append(f"bucket: {bucket}")
    if valid_until is not None:
        lines.append(f"valid_until: '{valid_until}'")
    lines += ["---", "", body, ""]
    return "\n".join(lines)


@pytest.fixture
def wiki_with_bucket_pages(tmp_path: Path) -> Path:
    knowledge_root = tmp_path / "knowledge"
    wiki = knowledge_root / "wiki"
    wiki.mkdir(parents=True)

    # Expired daily -> KILL.
    (wiki / "status-monday.md").write_text(
        _page(
            name="Monday status",
            bucket="daily",
            valid_until="2020-01-01",
            body="Monday's status, long expired.",
        ),
        encoding="utf-8",
    )
    # Daily, no valid_until -> RETAIN (fail-open, athenaeum#308 posture).
    (wiki / "status-open.md").write_text(
        _page(
            name="Open status",
            bucket="daily",
            valid_until=None,
            body="Daily status with no expiry set.",
        ),
        encoding="utf-8",
    )
    # Daily, not-yet-expired -> RETAIN.
    (wiki / "status-future.md").write_text(
        _page(
            name="Future status",
            bucket="daily",
            valid_until="2099-01-01",
            body="Daily status not yet expired.",
        ),
        encoding="utf-8",
    )
    # Expired weekly -> RETAIN (AC6: only daily is ever swept).
    (wiki / "weekly-report.md").write_text(
        _page(
            name="Weekly report",
            bucket="weekly",
            valid_until="2020-01-01",
            body="An expired WEEKLY page -- must never be swept.",
        ),
        encoding="utf-8",
    )
    # Expired durable -> RETAIN.
    (wiki / "durable-fact.md").write_text(
        _page(
            name="Durable fact",
            bucket="durable",
            valid_until="2020-01-01",
            body="An expired DURABLE page -- must never be swept.",
        ),
        encoding="utf-8",
    )
    # Expired, unbucketed -> RETAIN.
    (wiki / "unbucketed.md").write_text(
        _page(
            name="Unbucketed",
            bucket=None,
            valid_until="2020-01-01",
            body="Expired but no bucket at all -- not this module's business.",
        ),
        encoding="utf-8",
    )

    _git_init(knowledge_root)
    return knowledge_root


class TestDiscoverDailyBucketPages:
    def test_finds_only_daily_bucket_pages(self, wiki_with_bucket_pages: Path) -> None:
        wiki = wiki_with_bucket_pages / "wiki"
        found = {p.name for p in discover_daily_bucket_pages(wiki)}
        assert found == {"status-monday.md", "status-open.md", "status-future.md"}

    def test_missing_wiki_root_is_empty(self, tmp_path: Path) -> None:
        assert discover_daily_bucket_pages(tmp_path / "nonexistent") == []


class TestBuildSweepReport:
    def test_kill_and_retain_lists(self, wiki_with_bucket_pages: Path) -> None:
        wiki = wiki_with_bucket_pages / "wiki"
        report = build_sweep_report(_wiki_store(wiki))
        kill_names = {c.path.name for c in report.kill}
        retain_names = {p.name for p, _ in report.retained}

        assert kill_names == {"status-monday.md"}
        assert "status-open.md" in retain_names
        assert "status-future.md" in retain_names
        # scanned only counts bucket:daily pages -- weekly/durable/unbucketed
        # are never even candidates.
        assert report.scanned == 3

    def test_every_kill_has_a_reason(self, wiki_with_bucket_pages: Path) -> None:
        wiki = wiki_with_bucket_pages / "wiki"
        report = build_sweep_report(_wiki_store(wiki))
        for cand in report.kill:
            assert cand.reason

    def test_as_of_rewind(self, wiki_with_bucket_pages: Path) -> None:
        # Rewinding to a date before status-monday's valid_until means it
        # was NOT yet expired at that point in history.
        wiki = wiki_with_bucket_pages / "wiki"
        report = build_sweep_report(_wiki_store(wiki), as_of=date(2019, 1, 1))
        assert report.kill == []

    def test_never_touches_weekly_or_durable_or_unbucketed(
        self, wiki_with_bucket_pages: Path
    ) -> None:
        wiki = wiki_with_bucket_pages / "wiki"
        report = build_sweep_report(_wiki_store(wiki))
        kill_names = {c.path.name for c in report.kill}
        assert "weekly-report.md" not in kill_names
        assert "durable-fact.md" not in kill_names
        assert "unbucketed.md" not in kill_names


class TestApplySweep:
    def test_apply_archives_only_expired_daily(self, wiki_with_bucket_pages: Path) -> None:
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        retained_bytes = (wiki / "status-open.md").read_bytes()

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)

        assert report.committed is True
        assert not (wiki / "status-monday.md").exists()
        # Retained pages are byte-identical and untouched.
        assert (wiki / "status-open.md").read_bytes() == retained_bytes
        assert (wiki / "status-future.md").exists()
        assert (wiki / "weekly-report.md").exists()
        assert (wiki / "durable-fact.md").exists()
        assert (wiki / "unbucketed.md").exists()

    def test_removal_is_git_recoverable(self, wiki_with_bucket_pages: Path) -> None:
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        report = build_sweep_report(_wiki_store(wiki))
        apply_sweep(_root_store(knowledge_root), report)

        # The page is gone from HEAD (the archive commit) but recoverable
        # from the commit immediately before it -- no Commit A snapshot was
        # needed here (the fixture's initial commit already covers this
        # page byte-for-byte), so HEAD~1 is that initial commit.
        assert not (wiki / "status-monday.md").exists()
        show = _git(knowledge_root, "show", "HEAD~1:wiki/status-monday.md")
        assert "Monday" in show.stdout

    def test_commit_is_scoped_to_kill_list(self, wiki_with_bucket_pages: Path) -> None:
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        unrelated = knowledge_root / "unrelated.md"
        unrelated.write_text("pre-staged work\n", encoding="utf-8")
        _git(knowledge_root, "add", "unrelated.md")

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)
        assert report.committed is True

        names = _git(knowledge_root, "show", "--name-only", "--format=", "HEAD")
        assert "unrelated.md" not in names.stdout
        assert "wiki/status-monday.md" in names.stdout
        staged = _git(knowledge_root, "diff", "--cached", "--name-only")
        assert "unrelated.md" in staged.stdout

    def test_empty_kill_list_is_noop(self, tmp_path: Path) -> None:
        knowledge_root = tmp_path / "knowledge"
        wiki = knowledge_root / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "status-future.md").write_text(
            _page(name="x", bucket="daily", valid_until="2099-01-01", body="not expired"),
            encoding="utf-8",
        )
        _git_init(knowledge_root)
        head_before = _git(knowledge_root, "rev-parse", "HEAD").stdout.strip()

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)

        assert report.kill == []
        assert report.committed is False
        head_after = _git(knowledge_root, "rev-parse", "HEAD").stdout.strip()
        assert head_before == head_after

    def test_apply_without_git_no_longer_refuses(self, tmp_path: Path) -> None:
        knowledge_root = tmp_path / "knowledge"
        wiki = knowledge_root / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "status-monday.md").write_text(
            _page(name="x", bucket="daily", valid_until="2020-01-01", body="expired"),
            encoding="utf-8",
        )
        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)

        assert report.errors == []
        assert report.applied is True
        assert not (wiki / "status-monday.md").exists()

    def test_uncommitted_page_is_snapshotted_before_removal(
        self, wiki_with_bucket_pages: Path
    ) -> None:
        # A page written/edited since its last commit must still be
        # recoverable -- the provenance-snapshot commit (Commit A) catches
        # this, not just Commit B's git rm.
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        stale_page = wiki / "status-monday.md"
        stale_page.write_text(
            _page(
                name="Monday status",
                bucket="daily",
                valid_until="2020-01-01",
                body="EDITED after the initial commit, never committed.",
            ),
            encoding="utf-8",
        )

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)
        assert report.committed is True

        # Recoverable from the immediately-preceding commit (the snapshot),
        # carrying the EDITED content -- not the stale initial-commit body.
        show = _git(knowledge_root, "show", "HEAD~1:wiki/status-monday.md")
        assert "EDITED after the initial commit" in show.stdout


class TestContactRecordSettle:
    """Issue athenaeum#2217 (AC3): a swept page's contact record is retired
    (no successor — a decay sweep never records a merge target), with the
    uid read from the page's OWN frontmatter before it is removed."""

    def _config(self) -> dict:
        return {"storage": {"mapping": {"pii": "excluded"}}}

    def test_swept_page_leaves_no_live_contact_record(self, tmp_path: Path) -> None:
        from athenaeum import pii

        knowledge_root = tmp_path / "knowledge"
        wiki = knowledge_root / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "aaaa1111-status.md").write_text(
            "---\nuid: aaaa1111\nname: Status\ntype: feedback\nbucket: daily\n"
            "valid_until: '2020-01-01'\n---\n\nExpired status, long gone.\n",
            encoding="utf-8",
        )
        (knowledge_root / "athenaeum.yaml").write_text(
            "storage:\n  mapping:\n    pii: excluded\n", encoding="utf-8"
        )
        _git_init(knowledge_root)
        contacts_root = pii.contacts_surface_root(knowledge_root, self._config())
        contacts_root.mkdir(parents=True, exist_ok=True)
        record = contacts_root / "aaaa1111.md"
        record.write_text(
            "---\nuid: aaaa1111\npii: true\nemails:\n  - 'a@example.org'\n---\nSynthetic.\n",
            encoding="utf-8",
        )

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report, config=self._config())

        assert report.committed is True
        assert not record.exists()
        assert pii.resolve_contact_record_for_uid(contacts_root, "aaaa1111") is None
        ledger_rows = [
            line
            for line in pii.default_record_retirement_log_path(
                contacts_root
            ).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(ledger_rows) == 1
        assert '"folded_into":null' in ledger_rows[0]

    def test_unmapped_pii_surface_is_a_noop(self, wiki_with_bucket_pages: Path) -> None:
        # No `storage.mapping.pii` configured — mirrors every other
        # existing test in this module: the settle wrapper no-ops, so
        # nothing about the archive itself changes.
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)

        assert report.committed is True
        assert not (wiki / "status-monday.md").exists()


class TestSweepLedger:
    """Issue athenaeum#969 AC1: one durable ledger record per archived page,
    written BEFORE the archival `git rm`, refusing to archive on write
    failure. The ledger is the ``ledgers`` object ``wiki/_decay_sweep_records.jsonl``
    of the knowledge root's store (athenaeum#3662), never a page of the corpus.
    """

    def test_one_record_per_archived_page(self, wiki_with_bucket_pages: Path) -> None:
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)
        assert report.committed is True

        records = _ledger(knowledge_root)
        assert len(records) == 1
        rec = records[0]
        assert rec["page"] == "wiki/status-monday.md"
        assert rec["bucket"] == "daily"
        assert rec["valid_until"] == "2020-01-01"
        assert rec["swept_at"]  # non-empty timestamp
        assert rec["recovering_commit"]  # non-empty SHA

    def test_ledger_is_a_store_ledger_never_a_page(
        self, wiki_with_bucket_pages: Path, tmp_path: Path
    ) -> None:
        """The ledger is the store's ``ledgers`` object, not a page the next sweep reads,
        and nothing lands in the cache dir (athenaeum#3662)."""
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        report = build_sweep_report(_wiki_store(wiki))
        apply_sweep(_root_store(knowledge_root), report)

        assert (wiki / SWEEP_LEDGER_FILENAME).is_file()
        assert not (resolve_cache_dir() / SWEEP_LEDGER_FILENAME).exists()
        again = build_sweep_report(_wiki_store(wiki))
        swept = [c.path for c in again.kill] + [p for p, _ in again.retained]
        assert wiki / SWEEP_LEDGER_FILENAME not in swept

    def test_ledger_record_carries_no_page_content(
        self, wiki_with_bucket_pages: Path
    ) -> None:
        """"That-and-why, never content" (issue athenaeum#969 AC1)."""
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        report = build_sweep_report(_wiki_store(wiki))
        apply_sweep(_root_store(knowledge_root), report)

        raw = (wiki / SWEEP_LEDGER_FILENAME).read_text(encoding="utf-8")
        assert "Monday's status, long expired" not in raw

    def test_multiple_kill_pages_get_one_record_each(self, tmp_path: Path) -> None:
        knowledge_root = tmp_path / "knowledge"
        wiki = knowledge_root / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "a.md").write_text(
            _page(name="a", bucket="daily", valid_until="2020-01-01", body="a"),
            encoding="utf-8",
        )
        (wiki / "b.md").write_text(
            _page(name="b", bucket="daily", valid_until="2020-06-01", body="b"),
            encoding="utf-8",
        )
        _git_init(knowledge_root)

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)
        assert report.committed is True

        records = _ledger(knowledge_root)
        assert {r["page"] for r in records} == {"wiki/a.md", "wiki/b.md"}
        assert {r["valid_until"] for r in records} == {"2020-01-01", "2020-06-01"}

    def test_recovering_commit_recovers_the_page_when_already_committed(
        self, wiki_with_bucket_pages: Path
    ) -> None:
        """The recorded SHA is genuinely the one that recovers the page —
        checked independently of the two-commit implementation detail (never
        assumes ``HEAD~1``, just asks git to recover from the recorded SHA)."""
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        report = build_sweep_report(_wiki_store(wiki))
        apply_sweep(_root_store(knowledge_root), report)

        rec = _ledger(knowledge_root)[0]
        recovering_sha = rec["recovering_commit"]

        show = _git(knowledge_root, "show", f"{recovering_sha}:wiki/status-monday.md")
        assert "Monday" in show.stdout

        # And the negative check: HEAD itself (post-archive) no longer has it.
        head_show = subprocess.run(
            ["git", "show", "HEAD:wiki/status-monday.md"],
            cwd=str(knowledge_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert head_show.returncode != 0

    def test_recovering_commit_recovers_an_edited_uncommitted_page(
        self, wiki_with_bucket_pages: Path
    ) -> None:
        """When Commit A (the provenance snapshot) actually runs because the
        page was edited since its last commit, the recorded SHA must be
        Commit A's SHA -- not the earlier, stale commit."""
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        (wiki / "status-monday.md").write_text(
            _page(
                name="Monday status",
                bucket="daily",
                valid_until="2020-01-01",
                body="EDITED after the initial commit, never committed.",
            ),
            encoding="utf-8",
        )

        report = build_sweep_report(_wiki_store(wiki))
        apply_sweep(_root_store(knowledge_root), report)

        rec = _ledger(knowledge_root)[0]
        recovering_sha = rec["recovering_commit"]
        show = _git(knowledge_root, "show", f"{recovering_sha}:wiki/status-monday.md")
        assert "EDITED after the initial commit" in show.stdout

    def test_ledger_write_failure_refuses_archive(
        self, wiki_with_bucket_pages: Path
    ) -> None:
        """The teeth of AC1: a genuine ledger-write failure (a directory sits
        where the store ledger goes, so the store cannot write it) must abort
        BEFORE `git rm` -- nothing archived, nothing committed."""
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        (wiki / SWEEP_LEDGER_FILENAME).mkdir()

        head_before = _git(knowledge_root, "rev-parse", "HEAD").stdout.strip()

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)

        assert report.committed is False
        assert report.errors
        assert any("ledger" in err.lower() for err in report.errors)
        # Nothing archived: the page is untouched and HEAD did not move
        # (Commit A was a no-op here since the fixture's page is already
        # fully committed, so refusing before Commit B leaves HEAD alone).
        assert (wiki / "status-monday.md").exists()
        head_after = _git(knowledge_root, "rev-parse", "HEAD").stdout.strip()
        assert head_after == head_before

    def test_ledger_write_failure_via_monkeypatch_also_refuses(
        self, wiki_with_bucket_pages: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Same refusal, injected at the function boundary instead of the
        filesystem -- covers ``apply_sweep``'s except-and-abort branch
        directly regardless of what kind of exception the writer raises."""
        import athenaeum.decay_sweep as decay_sweep_mod

        def _boom(*args: object, **kwargs: object) -> None:
            raise OSError("simulated disk-full ledger write failure")

        monkeypatch.setattr(decay_sweep_mod, "write_sweep_ledger", _boom)

        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"
        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)

        assert report.committed is False
        assert report.errors
        assert any("ledger" in err.lower() for err in report.errors)
        assert (wiki / "status-monday.md").exists()

    def test_empty_kill_list_never_writes_ledger(self, tmp_path: Path) -> None:
        knowledge_root = tmp_path / "knowledge"
        wiki = knowledge_root / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "status-future.md").write_text(
            _page(name="x", bucket="daily", valid_until="2099-01-01", body="not expired"),
            encoding="utf-8",
        )
        _git_init(knowledge_root)

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)

        assert report.committed is False
        assert not (wiki / SWEEP_LEDGER_FILENAME).exists()

    def test_apply_sweep_writes_the_store_and_never_the_cache_dir(
        self, wiki_with_bucket_pages: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#3662: the record lands in the store; the cache dir gets no ledger."""
        cache = tmp_path / "explicit-cache"
        monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
        knowledge_root = wiki_with_bucket_pages
        wiki = knowledge_root / "wiki"

        report = build_sweep_report(_wiki_store(wiki))
        report = apply_sweep(_root_store(knowledge_root), report)
        assert report.committed is True

        assert [r["page"] for r in _ledger(knowledge_root)] == ["wiki/status-monday.md"]
        assert not (cache / SWEEP_LEDGER_FILENAME).exists()


class TestSweepLedgerPrimitives:
    """Direct tests of the ledger read/write primitives, independent of the
    sweep pipeline (issue athenaeum#969 AC1)."""

    def test_read_missing_ledger_is_empty(self, tmp_path: Path) -> None:
        root = tmp_path / "knowledge"
        root.mkdir()
        assert read_sweep_ledger(facade_for(root)) == []

    def test_write_then_read_round_trips(self, tmp_path: Path) -> None:
        root = tmp_path / "knowledge"
        root.mkdir()
        store = facade_for(root)
        rec = SweepLedgerRecord(
            page="wiki/x.md",
            bucket="daily",
            valid_until="2020-01-01",
            swept_at="2026-08-20T00:00:00Z",
            recovering_commit="deadbeef",
        )
        write_sweep_ledger([rec], store=store)
        got = read_sweep_ledger(store)
        assert got == [
            {
                "v": 1,
                "page": "wiki/x.md",
                "bucket": "daily",
                "valid_until": "2020-01-01",
                "swept_at": "2026-08-20T00:00:00Z",
                "recovering_commit": "deadbeef",
            }
        ]

    def test_write_raises_when_the_store_cannot_write(self, tmp_path: Path) -> None:
        root = tmp_path / "knowledge"
        (root / "wiki" / SWEEP_LEDGER_FILENAME).mkdir(parents=True)
        rec = SweepLedgerRecord(
            page="wiki/x.md",
            bucket="daily",
            valid_until=None,
            swept_at="2026-08-20T00:00:00Z",
            recovering_commit="deadbeef",
        )
        with pytest.raises(IsADirectoryError):
            write_sweep_ledger([rec], store=facade_for(root))


class TestNoLLMCalls:
    """Structural assertion (issue athenaeum#904 AC6): no function in this module
    accepts an LLM client/provider/model parameter -- there is nothing for an
    LLM call to hang off of."""

    def test_build_sweep_report_has_no_client_param(self) -> None:
        params = inspect.signature(build_sweep_report).parameters
        assert not any(
            name in ("client", "provider", "model", "llm") for name in params
        )

    def test_apply_sweep_has_no_client_param(self) -> None:
        params = inspect.signature(apply_sweep).parameters
        assert not any(
            name in ("client", "provider", "model", "llm") for name in params
        )

    def test_discover_has_no_client_param(self) -> None:
        params = inspect.signature(discover_daily_bucket_pages).parameters
        assert not any(
            name in ("client", "provider", "model", "llm") for name in params
        )


class TestSweepUndoArea:
    """athenaeum#3618: an undo copy before every removal, on every storage medium."""

    @staticmethod
    def _store(tmp_path: Path, kind: str) -> tuple[Path, dict[str, object] | None]:
        """A knowledge root with one expired daily page, for the three store kinds."""
        root = tmp_path / "knowledge"
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "status-monday.md").write_text(
            _page(name="x", bucket="daily", valid_until="2020-01-01", body="UNDO-BODY"),
            encoding="utf-8",
        )
        config: dict[str, object] | None = None
        if kind == "git":
            _git_init(root)
        elif kind == "synced-folder":
            config = {"storage": {"history": "none"}}
        else:
            assert kind == "plain-directory"
        return root, config

    @pytest.mark.parametrize("kind", ["git", "synced-folder", "plain-directory"])
    def test_undo_copy_restores_the_swept_page(self, tmp_path: Path, kind: str) -> None:
        root, config = self._store(tmp_path, kind)
        page = root / "wiki" / "status-monday.md"
        original = page.read_bytes()

        report = apply_sweep(
            _root_store(root), build_sweep_report(_wiki_store(root / "wiki")), config=config
        )

        assert report.errors == []
        assert report.applied is True
        assert not page.exists()
        store = facade_for(root, config)
        with acting_as(Caller.system("cli")):
            ref = store.ref_for_path(str(page))
            ids = find_undo(ref, cache_dir=resolve_cache_dir())
            assert len(ids) == 1
            restore_undo(store, ids[0], cache_dir=resolve_cache_dir())
        assert page.read_bytes() == original
        # The ledger row keeps its shape on every medium; only a git store has a commit.
        (row,) = _ledger(root) if config is None else read_sweep_ledger(store)
        assert set(row) == {"v", "page", "bucket", "valid_until", "swept_at", "recovering_commit"}
        assert bool(row["recovering_commit"]) is (kind == "git")

    @pytest.mark.parametrize("kind", ["git", "synced-folder", "plain-directory"])
    def test_undo_copy_failure_keeps_the_page(
        self, tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import athenaeum.decay_sweep as ds

        def boom(*_a: object, **_k: object) -> str:
            raise OSError("undo area is read-only")

        monkeypatch.setattr(ds, "put_undo_for_path", boom)
        root, config = self._store(tmp_path, kind)
        page = root / "wiki" / "status-monday.md"
        head = _git(root, "rev-parse", "HEAD").stdout.strip() if kind == "git" else None

        report = apply_sweep(
            _root_store(root), build_sweep_report(_wiki_store(root / "wiki")), config=config
        )

        assert report.applied is False
        assert any("undo copy could not be written" in e for e in report.errors)
        assert page.exists()
        if head is not None:
            assert _git(root, "rev-parse", "HEAD").stdout.strip() == head


def test_archive_with_a_held_untracked_page_completes_and_never_commits_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """athenaeum#3618: a page git never tracked (held out of commits) is copied to the undo
    area and removed; Commit B must not name it, or ``git add`` fails after the removal."""
    from athenaeum.decay_sweep import archive_via_two_commit_git_rm
    from athenaeum.storage.backends import git as git_backend

    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    root = tmp_path / "kb"
    (root / "wiki").mkdir(parents=True)
    (root / "raw").mkdir()
    (root / "wiki" / "a.md").write_text("tracked page\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "seed"], check=True)
    (root / "raw" / "held.md").write_text("held bytes\n", encoding="utf-8")

    def hold(repo: Path, rels: list[str]) -> list[str]:
        return [r for r in rels if r.startswith("raw/") and (Path(repo) / r).is_file()]

    monkeypatch.setitem(git_backend._RAW_HOLDS, root.resolve(), hold)
    result = archive_via_two_commit_git_rm(
        root,
        ["wiki/a.md", "raw/held.md"],
        snapshot_message="snap",
        archive_message="archive",
        cache_dir=tmp_path / "cache",
    )
    assert result.errors == []
    assert result.committed is True
    assert not (root / "wiki" / "a.md").exists()
    assert not (root / "raw" / "held.md").exists()
    log = subprocess.run(
        ["git", "-C", str(root), "log", "--all", "--name-only", "--format="],
        capture_output=True,
        text=True,
    ).stdout
    assert "raw/held.md" not in log
    assert list((tmp_path / "cache" / "undo").glob("*.undo"))


class TestStoreReferenceArguments:
    """``build_sweep_report`` and ``discover_daily_bucket_pages`` take a store or a directory."""

    def test_the_wiki_may_be_given_as_store_or_old_keyword(self, tmp_path: Path) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "old.md").write_text(
            _page(name="old", bucket="daily", valid_until="2020-01-01", body="b"),
            encoding="utf-8",
        )
        assert [p.name for p in discover_daily_bucket_pages(wiki_root=wiki)] == ["old.md"]
        assert [p.name for p in discover_daily_bucket_pages(wiki)] == ["old.md"]
        for report in (
            build_sweep_report(_wiki_store(wiki)),
            build_sweep_report(wiki_root=wiki),
            build_sweep_report(_wiki_store(wiki), knowledge_root=tmp_path),
        ):
            assert [c.path.name for c in report.kill] == ["old.md"]

    def test_a_wiki_nested_in_a_store_opened_higher_up(self, tmp_path: Path) -> None:
        from athenaeum import storage

        wiki = tmp_path / "knowledge" / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "old.md").write_text(
            _page(name="old", bucket="daily", valid_until="2020-01-01", body="b"),
            encoding="utf-8",
        )
        with acting_as(Caller.system("cli")):
            store = storage.open_facade({"storage": {"history": "none"}}, tmp_path, create=True)
            try:
                assert [p.name for p in discover_daily_bucket_pages(wiki)] == ["old.md"]
                report = build_sweep_report(
                    _wiki_store(wiki), knowledge_root=tmp_path / "knowledge"
                )
                assert [c.path.name for c in report.kill] == ["old.md"]
                assert report.errors == []
            finally:
                close = getattr(store, "close", None)
                if callable(close):
                    close()
