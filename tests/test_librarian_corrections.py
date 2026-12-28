# SPDX-License-Identifier: Apache-2.0
"""Wiring-level tests for the field-correction phase (issue athenaeum#797,
slice 5): `_run_correction_phase` inside `librarian.run()`.

Unit-level applier/routing coverage lives in `tests/test_corrections.py`;
this file covers the WIRING claims a green unit suite does not establish —
phase ordering, the zero-LLM-calls invariant (with a positive control), and
at least one full `run()` pass over a synthetic §11 worked-example batch.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import athenaeum.librarian as librarian_mod
from athenaeum.librarian import RunContext, TokenUsage, _run_correction_phase, run
from athenaeum.storage import facade_for
from tests.store_support import run_roots, scratch_store


def _git_init(root: Path) -> None:
    subprocess.run(["git", "init", "-q", "-b", "test-branch"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)


def _make_ctx(tmp_path: Path, config: dict | None = None) -> RunContext:
    ctx = RunContext(
        raw_root=tmp_path / "raw",
        wiki_root=tmp_path / "wiki",
        knowledge_root=tmp_path,
        dry_run=False,
        max_files=None,
        max_api_calls=None,
        max_runtime=3600,
        cluster_only=False,
        merge_only=False,
        strict_budget=False,
        batch_mode=None,
        retire=None,
        push_after_run=None,
        pull_before_run=None,
        projects_root=None,
        install_signal_handlers=False,
        changed_paths=None,
        full_compile=False,
        now=datetime.now(timezone.utc),
        heartbeat=None,
        out_run_stats=None,
    )
    run_roots(ctx)
    ctx.config = config
    ctx.usage = TokenUsage()
    ctx.run_deadline = None
    return ctx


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
    page.write_text("\n".join(lines) + f"\n\n# {meta.get('name')}\n\nBody.\n", encoding="utf-8")
    return page


def _batch(*records: dict, submitter: str = "graph-writer", **envelope_overrides) -> str:
    envelope = {
        "record": "batch",
        "schema_version": 1,
        "submitter": submitter,
        "batch_id": "20260806T030000Z-1a2b3c4d",
        "created_at": "2026-08-06T03:00:00Z",
    }
    envelope.update(envelope_overrides)
    lines = [json.dumps(envelope)]
    lines.extend(json.dumps(r) for r in records)
    return "\n".join(lines) + "\n"


class TestZeroLLMCalls:
    def test_no_calls_on_real_batch(self, tmp_path: Path) -> None:
        _write_page(tmp_path / "wiki", "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        raw = tmp_path / "raw" / "graph-writer"
        raw.mkdir(parents=True)
        (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
            _batch(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "add",
                    "field": "backlinks",
                    "value": "company-b",
                    "source": "script:graph-writer",
                    "observed_at": "2026-08-06T03:00:00Z",
                }
            )
        )
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"backlinks": {"shape": "list", "writers": ["graph-writer"]}}
                }
            }
        }
        ctx = _make_ctx(tmp_path, config)
        before = ctx.usage.api_calls
        _run_correction_phase(ctx)
        assert ctx.usage.api_calls == before
        assert ctx.corrections_summary is not None
        assert ctx.corrections_summary["dispositions"].get("applied") == 1

    def test_positive_control_detects_a_violation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Proves the zero-calls assertion is load-bearing, not decorative:
        if the phase's underlying orchestration ever bumps ``usage.api_calls``
        (e.g. a future edit accidentally threads an LLM client through), the
        assertion in `_run_correction_phase` must catch it."""
        (tmp_path / "raw").mkdir()

        def _sabotaged_run_correction_phase(**kwargs):
            # Simulate an LLM call leaking into the "zero-LLM-calls" phase.
            return {
                "batches_processed": 0,
                "batches_carried_over": 0,
                "dispositions": {},
                "records_total": 0,
            }

        ctx = _make_ctx(tmp_path, None)

        def _sabotaged(**kwargs):
            ctx.usage.api_calls += 1
            return _sabotaged_run_correction_phase(**kwargs)

        monkeypatch.setattr(librarian_mod, "run_correction_phase", _sabotaged)
        with pytest.raises(AssertionError, match="zero LLM calls"):
            _run_correction_phase(ctx)


class TestPhaseOrdering:
    def test_correction_phase_runs_before_entity_tier_phase(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        order: list[str] = []

        real_correction = librarian_mod._run_correction_phase
        real_entity = librarian_mod._run_entity_tier_phase

        def _spy_correction(ctx):
            order.append("correction")
            return real_correction(ctx)

        def _spy_entity(ctx):
            order.append("entity")
            return real_entity(ctx)

        monkeypatch.setattr(librarian_mod, "_run_correction_phase", _spy_correction)
        monkeypatch.setattr(librarian_mod, "_run_entity_tier_phase", _spy_entity)

        root = tmp_path / "knowledge"
        root.mkdir()
        wiki = root / "wiki"
        (wiki / "_schema").mkdir(parents=True)
        (wiki / "_schema" / "types.md").write_text("# Types\n\n| Type |\n|------|\n| person |\n")
        (wiki / "_schema" / "tags.md").write_text("# Tags\n\n| Tag |\n|-----|\n| active |\n")
        (wiki / "_schema" / "access-levels.md").write_text(
            "# Access\n\n| Level |\n|-------|\n| internal |\n"
        )
        raw = root / "raw" / "sessions"
        raw.mkdir(parents=True)

        subprocess.run(["git", "init", "-q", "-b", "test-branch"], cwd=root, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=root, check=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)

        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        run(facade_for(root), max_runtime=30)

        assert order.index("correction") < order.index("entity")


class TestWorkedExampleEndToEnd:
    def test_11_2_bulk_relationship_graph(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """§11.2: bulk relationship-graph batch, applied end-to-end through
        the public `run()` entrypoint against a synthetic scratch tree."""
        root = tmp_path / "knowledge"
        root.mkdir()
        wiki = root / "wiki"
        (wiki / "_schema").mkdir(parents=True)
        (wiki / "_schema" / "types.md").write_text("# Types\n\n| Type |\n|------|\n| person |\n")
        (wiki / "_schema" / "tags.md").write_text("# Tags\n\n| Tag |\n|-----|\n| active |\n")
        (wiki / "_schema" / "access-levels.md").write_text(
            "# Access\n\n| Level |\n|-------|\n| internal |\n"
        )
        alex_meta = {"uid": "person-alex-doe-a1b2c3d4", "type": "person", "name": "Alex Doe"}
        _write_page(wiki, "alex.md", alex_meta)
        blair_meta = {"uid": "person-blair-roe-11ff22ee", "type": "person", "name": "Blair Roe"}
        _write_page(wiki, "blair.md", blair_meta)

        raw = root / "raw" / "graph-writer"
        raw.mkdir(parents=True)
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _batch(
                {
                    "record": "correction",
                    "correction_id": "a1",
                    "target": {"uid": "person-alex-doe-a1b2c3d4"},
                    "value": "company-northwind-77aa11bc",
                },
                {
                    "record": "correction",
                    "correction_id": "b2",
                    "target": {"uid": "person-blair-roe-11ff22ee"},
                    "value": "company-northwind-77aa11bc",
                },
                submitter="graph-writer",
                defaults={
                    "op": "add",
                    "field": "backlinks",
                    "source": "script:graph-writer",
                    "observed_at": "2026-08-06T03:00:00Z",
                },
            )
        )

        subprocess.run(["git", "init", "-q", "-b", "test-branch"], cwd=root, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=root, check=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)

        config_path = root / "athenaeum.yaml"
        config_path.write_text(
            "librarian:\n"
            "  corrections:\n"
            "    fields:\n"
            "      backlinks:\n"
            "        shape: list\n"
            "        writers: [graph-writer]\n"
        )

        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        rc = run(facade_for(root), max_runtime=30)
        assert rc == 0

        alex_text = (wiki / "alex.md").read_text()
        blair_text = (wiki / "blair.md").read_text()
        assert "company-northwind-77aa11bc" in alex_text
        assert "company-northwind-77aa11bc" in blair_text

        ledger = wiki / "_corrections_applied.jsonl"
        assert ledger.exists()
        record = json.loads(ledger.read_text().splitlines()[0])
        assert record["records_total"] == 2
        assert record["dispositions"].get("applied") == 2

        # The batch was retired -- no longer sitting in raw/.
        assert not batch.exists()
        # Nothing escalated for this fully-conformant batch.
        assert not (wiki / "_pending_questions.md").exists()

    def _seed_scratch_tree(self, root: Path, meta: dict) -> tuple[Path, Path]:
        """Shared scaffolding for the §11 end-to-end tests: schema tables, one
        entity page, and a git-initialized ``knowledge_root`` (mirrors
        `test_11_2_bulk_relationship_graph`'s exact seeding pattern)."""
        wiki = root / "wiki"
        (wiki / "_schema").mkdir(parents=True)
        (wiki / "_schema" / "types.md").write_text("# Types\n\n| Type |\n|------|\n| person |\n")
        (wiki / "_schema" / "tags.md").write_text("# Tags\n\n| Tag |\n|-----|\n| active |\n")
        (wiki / "_schema" / "access-levels.md").write_text(
            "# Access\n\n| Level |\n|-------|\n| internal |\n"
        )
        page = _write_page(wiki, "entity.md", meta)
        return wiki, page

    def _seed_git(self, root: Path) -> None:
        subprocess.run(["git", "init", "-q", "-b", "test-branch"], cwd=root, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=root, check=True
        )
        subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)

    def test_11_1_delivery_status_flag_monotone_and_pii_routed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """§11.1 end-to-end: a delivery-status monitor's `bounced` correction
        is BOTH the monotone case (§6.3) and the sensitivity-routed case
        (§7.1) -- it is set regardless of precedence AND lands on the PII
        surface rather than the entity page it named, even though the
        correction proposed entity frontmatter as the destination."""
        root = tmp_path / "knowledge"
        root.mkdir()
        meta = {"uid": "person-alex", "type": "person", "name": "Alex Doe"}
        wiki, page = self._seed_scratch_tree(root, meta)
        page_before = page.read_text()
        # The address stands on the contact record, not on the page.
        (root / "excluded").mkdir()
        (root / "excluded" / "person-alex.md").write_text(
            "---\nuid: person-alex\npii: true\nalt_emails:\n  - alex@example.org\n---\n",
            encoding="utf-8",
        )

        (root / "registry.json").write_text(
            json.dumps(
                {
                    "entities": {
                        "person-alex": {
                            "type": "person",
                            "handles": {"alt_emails": ["alex@example.org"]},
                        }
                    }
                }
            )
        )

        raw = root / "raw" / "delivery-monitor"
        raw.mkdir(parents=True)
        batch = raw / "20260806T140211Z-9f3ac1d2.jsonl"
        batch.write_text(
            _batch(
                {
                    "record": "correction",
                    "target": {"type": "person", "handle": {"alt_emails": "alex@example.org"}},
                    "op": "set",
                    "field": "bounced",
                    "value": "2026-08-06",
                    "note": "permanent delivery failure reported by the receiving server",
                },
                submitter="delivery-monitor",
                defaults={
                    "source": "api:delivery-monitor:2026-08-06",
                    "observed_at": "2026-08-06T14:01:55Z",
                },
            )
        )
        self._seed_git(root)

        config_path = root / "athenaeum.yaml"
        config_path.write_text(
            "librarian:\n"
            "  hold_unscreened_raw: false\n"
            "  corrections:\n"
            "    fields:\n"
            "      bounced:\n"
            "        shape: scalar\n"
            "        writers: [delivery-monitor]\n"
            "        monotone: true\n"
            "storage:\n"
            "  mapping:\n"
            "    pii: excluded\n"
            "  routes:\n"
            "    - page_type: person\n"
            "      fields: [emails, phones, former_emails, alt_emails, bounced]\n"
            "      to: [excluded]\n"
        )

        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        rc = run(facade_for(root), max_runtime=30)
        assert rc == 0

        # The entity page named by the correction is untouched.
        assert page.read_text() == page_before

        # The fact landed on the PII surface instead -- as the SAME markdown
        # contact-record shape `classify_contact_value`/`iter_contact_records`
        # read and write (issue athenaeum#872), not a parallel `{uid}.json`.
        from athenaeum.models import parse_frontmatter

        surface_file = root / "excluded" / "person-alex.md"
        assert surface_file.exists()
        surface_meta, _ = parse_frontmatter(surface_file.read_text())
        assert surface_meta["bounced"] == "2026-08-06"

        ledger = wiki / "_corrections_applied.jsonl"
        record = json.loads(ledger.read_text().splitlines()[0])
        assert record["dispositions"].get("routed-elsewhere") == 1
        assert not batch.exists()  # retired

    def test_11_3_third_party_enrichment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """§11.3: `api:` (rank 3) overwrites a `claude:`-sourced title (rank
        6) end-to-end through `run()`."""
        root = tmp_path / "knowledge"
        root.mkdir()
        meta = {"uid": "person-alex-doe-a1b2c3d4", "type": "person", "name": "Alex Doe"}
        wiki, page = self._seed_scratch_tree(root, meta)
        page.write_text(
            page.read_text().replace(
                "name: Alex Doe",
                "name: Alex Doe\ncurrent_title: Engineer\n"
                "field_sources:\n  current_title: 'claude:session-1'",
            )
        )

        raw = root / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        batch = raw / "20260806T060000Z-5e6f7a8b.jsonl"
        batch.write_text(
            _batch(
                {
                    "record": "correction",
                    "correction_id": "c3",
                    "target": {"uid": "person-alex-doe-a1b2c3d4"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                },
                submitter="enrichment-service",
                defaults={
                    "source": "api:enrichment-vendor:2026-08-06",
                    "observed_at": "2026-08-06T05:58:40Z",
                },
            )
        )
        self._seed_git(root)

        config_path = root / "athenaeum.yaml"
        config_path.write_text(
            "librarian:\n"
            "  corrections:\n"
            "    fields:\n"
            "      current_title:\n"
            "        shape: scalar\n"
            "        writers: [enrichment-service]\n"
        )

        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        rc = run(facade_for(root), max_runtime=30)
        assert rc == 0

        assert "current_title: VP Engineering" in page.read_text()

        ledger = wiki / "_corrections_applied.jsonl"
        record = json.loads(ledger.read_text().splitlines()[0])
        assert record["dispositions"].get("applied") == 1
        assert not batch.exists()  # retired

    def test_11_4_rolled_up_activity_counters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """§11.4: two rollup counters (not the underlying events, §12) applied
        end-to-end through `run()`, both hoisting `op` from envelope defaults
        and naming only `field`/`value` per record."""
        root = tmp_path / "knowledge"
        root.mkdir()
        meta = {"uid": "person-alex-doe-a1b2c3d4", "type": "person", "name": "Alex Doe"}
        wiki, page = self._seed_scratch_tree(root, meta)

        raw = root / "raw" / "cadence-tracker"
        raw.mkdir(parents=True)
        batch = raw / "20260806T070000Z-2c3d4e5f.jsonl"
        batch.write_text(
            _batch(
                {
                    "record": "correction",
                    "correction_id": "e5",
                    "target": {"uid": "person-alex-doe-a1b2c3d4"},
                    "field": "last_contacted_at",
                    "value": "2026-08-04",
                },
                {
                    "record": "correction",
                    "correction_id": "f6",
                    "target": {"uid": "person-alex-doe-a1b2c3d4"},
                    "field": "contact_count_90d",
                    "value": 7,
                },
                submitter="cadence-tracker",
                defaults={
                    "op": "set",
                    "source": "script:cadence-rollup",
                    "observed_at": "2026-08-06T07:00:00Z",
                },
            )
        )
        self._seed_git(root)

        config_path = root / "athenaeum.yaml"
        config_path.write_text(
            "librarian:\n"
            "  corrections:\n"
            "    fields:\n"
            "      last_contacted_at:\n"
            "        shape: scalar\n"
            "        writers: [cadence-tracker]\n"
            "      contact_count_90d:\n"
            "        shape: scalar\n"
            "        writers: [cadence-tracker]\n"
        )

        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        rc = run(facade_for(root), max_runtime=30)
        assert rc == 0

        text = page.read_text()
        assert "last_contacted_at: '2026-08-04'" in text or "last_contacted_at: 2026-08-04" in text
        assert "contact_count_90d: 7" in text

        ledger = wiki / "_corrections_applied.jsonl"
        record = json.loads(ledger.read_text().splitlines()[0])
        assert record["dispositions"].get("applied") == 2
        assert not batch.exists()  # retired


class TestBatchRetirement:
    def test_fully_deferred_batch_reruns_three_times_one_ledger_entry(
        self, tmp_path: Path
    ) -> None:
        """§5.4 regression for the athenaeum#414 failure class: a batch whose
        every record is `deferred-lower-precedence` (terminal on the FIRST
        pass) must be retired after that pass -- re-running the phase two
        more times must produce exactly ONE ledger entry and ZERO
        `_pending_questions.md` entries, because the delta gate does NOT
        cover a record that never attempts a write.
        """
        wiki = tmp_path / "wiki"
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        page.write_text(
            page.read_text().replace(
                "name: A",
                "name: A\ncurrent_title: CTO\n"
                "field_sources:\n  current_title: 'user:conv-1'",
            )
        )
        raw = tmp_path / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
            _batch(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T05:58:40Z",
                },
                submitter="enrichment-service",
            )
        )
        config = {
            "librarian": {
                "corrections": {
                    "fields": {
                        "current_title": {
                            "shape": "scalar",
                            "writers": ["enrichment-service"],
                        }
                    }
                }
            }
        }
        # issue athenaeum#978 (S3): retirement now refuses against a store
        # that is not versioned rather than falling back to a silent
        # unlink. Without a real git repo the batch would never be removed
        # and would be reprocessed on every one of the 3 passes below,
        # defeating exactly the "one ledger entry" assertion this test
        # exists to prove.
        _git_init(tmp_path)

        for _ in range(3):
            ctx = _make_ctx(tmp_path, config)
            _run_correction_phase(ctx)

        ledger = wiki / "_corrections_applied.jsonl"
        assert ledger.exists()
        lines = [ln for ln in ledger.read_text().splitlines() if ln.strip()]
        assert len(lines) == 1
        assert not (wiki / "_pending_questions.md").exists()


class TestEscalationDedup:
    def test_already_open_correction_id_not_double_filed(self, tmp_path: Path) -> None:
        """§8/§10.2: an escalation dedupes on `correction_id` against an
        already-open pending-questions entry."""
        from athenaeum.corrections import (
            compute_correction_id,
            render_correction_id_marker,
        )

        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        page.write_text(
            page.read_text().replace(
                "name: A", "name: A\ncurrent_title: CTO\nupdated: 2026-08-06"
            )
        )

        target = {"uid": "person-a"}
        cid = compute_correction_id(
            schema_version=1,
            target=target,
            op="set",
            field_name="current_title",
            value="VP Engineering",
        )
        pending = wiki / "_pending_questions.md"
        pending.write_text(
            "# Pending Questions\n\n"
            f'## [2026-08-06] Entity: "A" (from enrichment-service/prior.jsonl)\n'
            "- [ ] Resolve field-correction conflict for A\n\n"
            "**Conflict type**: field-correction\n"
            f"**Description**: prior escalation\n{render_correction_id_marker(cid)}\n"
        )
        before = pending.read_text()

        raw = tmp_path / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
            _batch(
                {
                    "record": "correction",
                    "target": target,
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    # Same rank (api:) as an implied api: incumbent, undated
                    # tie forced by an unparseable/absent comparison date.
                    "observed_at": "2026-08-06T05:58:40Z",
                },
                submitter="enrichment-service",
            )
        )
        # Force an equal-rank, differing-value, undated-tie escalation by
        # making the incumbent source ALSO api: with no comparable date.
        page.write_text(
            page.read_text()
            .replace("updated: 2026-08-06", "")
            .replace(
                "current_title: CTO",
                "current_title: CTO\nfield_sources:\n  current_title: 'api:apollo'",
            )
        )
        config = {
            "librarian": {
                "corrections": {
                    "fields": {
                        "current_title": {
                            "shape": "scalar",
                            "writers": ["enrichment-service"],
                        }
                    }
                }
            }
        }
        ctx = _make_ctx(tmp_path, config)
        _run_correction_phase(ctx)

        # No duplicate block appended for the same correction_id.
        after = pending.read_text()
        assert after.count(render_correction_id_marker(cid)) == 1
        assert before in after

    def test_cap_hit_emits_summary_line(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        """§10.2: hitting the escalation rate cap emits one summary line
        naming the submitter/field/count with the highest suppressed count —
        "the actionable signal anyway", not a silent drop."""
        wiki = tmp_path / "wiki"
        for uid in ("person-a", "person-b"):
            page = _write_page(wiki, f"{uid}.md", {"uid": uid, "type": "person", "name": uid})
            page.write_text(
                page.read_text().replace(
                    f"name: {uid}",
                    f"name: {uid}\ncurrent_title: CTO\n"
                    "field_sources:\n  current_title: 'api:apollo'",
                )
            )
        raw = tmp_path / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
            _batch(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T05:58:40Z",
                },
                {
                    "record": "correction",
                    "target": {"uid": "person-b"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T05:58:40Z",
                },
                submitter="enrichment-service",
            )
        )
        config = {
            "librarian": {
                "corrections": {
                    "fields": {
                        "current_title": {
                            "shape": "scalar",
                            "writers": ["enrichment-service"],
                        }
                    },
                    "max_escalations_per_run": 1,
                }
            }
        }
        with caplog.at_level("WARNING", logger="athenaeum.librarian"):
            _run_correction_phase(_make_ctx(tmp_path, config))

        summary_lines = [
            r.message for r in caplog.records if "escalation rate cap" in r.message
        ]
        assert len(summary_lines) == 1
        assert "enrichment-service" in summary_lines[0]
        assert "current_title" in summary_lines[0]
        assert "1 suppressed" in summary_lines[0]


class TestRatifiedApplyRoundTrip:
    def test_ratified_answer_applies_a_real_escalated_correction(
        self, tmp_path: Path, store
    ) -> None:
        """Issue athenaeum#1850: binds `answers.parse_escalated_correction`
        to the RENDERER `_escalate_one` actually writes, not a hand-typed
        copy of it. Same undated-tie setup as
        `TestEscalationDedup.test_already_open_correction_id_not_double_filed`
        — but here the block is driven to a real `escalated` disposition by
        `_run_correction_phase` fresh (no pre-seeded pending file), then
        flipped to `- [x]` with `ratify` and fed to `ingest_answers` with
        the SAME config the correction phase used. Without that config,
        `resolve_corrections_fields` returns `{}` and the block holds
        instead of applying."""
        from athenaeum.answer_ingest import ingest_answers
        from athenaeum.models import parse_frontmatter

        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        page.write_text(
            page.read_text().replace(
                "name: A",
                "name: A\ncurrent_title: CTO\nfield_sources:\n  current_title: 'api:apollo'",
            )
        )

        raw = tmp_path / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
            _batch(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    # Equal rank (api:) against the api:apollo incumbent, and
                    # the page carries no `updated:` — an undated tie, which
                    # §6.2 raises a tier for rather than settling.
                    "observed_at": "2026-08-06T05:58:40Z",
                },
                submitter="enrichment-service",
            )
        )
        config = {
            "librarian": {
                "corrections": {
                    "fields": {
                        "current_title": {
                            "shape": "scalar",
                            "writers": ["enrichment-service"],
                        }
                    }
                }
            }
        }
        ctx = _make_ctx(tmp_path, config)
        _run_correction_phase(ctx)

        pending = wiki / "_pending_questions.md"
        pending_text = pending.read_text()
        assert "field-correction" in pending_text
        assert "Target:" in pending_text
        assert "Correction ID:" in pending_text

        # Flip the ONE escalated block to answered/ratify.
        answered = pending_text.replace("- [ ]", "- [x]", 1) + "\nratify\n"
        pending.write_text(answered)

        count = ingest_answers(pending, store, config=config)
        assert count == 1
        assert 'Entity: "A"' not in pending.read_text()

        updated_meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
        assert updated_meta["current_title"] == "VP Engineering"
        assert updated_meta["field_sources"]["current_title"].startswith(
            "user:pending-question:"
        )

        archive_text = (wiki / "_pending_questions_archive.md").read_text()
        assert "**Write-back**: applied" in archive_text


    def test_removed_key_refuses_before_any_block_is_processed(
        self, tmp_path: Path, store
    ) -> None:
        """athenaeum#3162: with the removed ``librarian.corrections.sensitive_fields``
        key set, a run that would ratify a field correction is refused BEFORE
        any block is written back or archived, even when an ordinary answered
        block precedes the correction (no partial run to redo on the retry)."""
        import pytest

        from athenaeum.answer_ingest import ingest_answers
        from athenaeum.corrections import RemovedCorrectionsConfigError

        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        page.write_text(
            page.read_text().replace(
                "name: A",
                "name: A\ncurrent_title: CTO\nfield_sources:\n  current_title: 'api:apollo'",
            )
        )
        raw = tmp_path / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
            _batch(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T05:58:40Z",
                },
                submitter="enrichment-service",
            )
        )
        config: dict = {
            "librarian": {
                "corrections": {
                    "fields": {
                        "current_title": {
                            "shape": "scalar",
                            "writers": ["enrichment-service"],
                        }
                    }
                }
            }
        }
        _run_correction_phase(_make_ctx(tmp_path, config))

        pending = wiki / "_pending_questions.md"
        pending_text = pending.read_text()
        assert "field-correction" in pending_text
        ordinary = (
            '## [2026-04-20] Entity: "Acme Corp" '
            "(from sessions/20240406T120000Z-aabb0011.md)\n"
            "- [x] Is Acme still Series A after the 2026 recap?\n"
            "**Conflict type**: principled\n"
            "**Description**: Wiki says Series A; new raw implies Series B.\n"
            "\n"
            "Series B, closed March 2026.\n"
            "\n---\n\n"
        )
        head, sep, tail = pending_text.partition("## ")
        answered = head + ordinary + sep + tail.replace("- [ ]", "- [x]", 1) + "\nratify\n"
        pending.write_text(answered)

        config["librarian"]["corrections"]["sensitive_fields"] = {"emails": "pii"}
        with pytest.raises(RemovedCorrectionsConfigError):
            ingest_answers(pending, store, config=config)

        # Nothing was processed: the file is untouched, nothing archived, no
        # answer intake written, and the page keeps its old value.
        assert pending.read_text() == answered
        assert not (wiki / "_pending_questions_archive.md").exists()
        answers_dir = tmp_path / "raw" / "answers"
        assert not answers_dir.exists() or not any(answers_dir.iterdir())
        assert "current_title: CTO" in page.read_text()


class TestSchemaAmendmentProposal:
    def test_propose_amendment_reaches_pending_questions(self, tmp_path: Path) -> None:
        """§7.2/§5.4 regression: `held-schema-proposal` is "a schema
        amendment... through the existing human-decision surface" and is
        "terminal once the question or proposal is recorded" -- it must
        actually reach `_pending_questions.md`, the same surface `escalated`
        uses, not merely report the disposition string with nothing recorded
        anywhere an operator can act on."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        raw = tmp_path / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        batch_path = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch_path.write_text(
            _batch(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "custom_attr",
                    "value": "some-value",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T00:00:00Z",
                },
                submitter="enrichment-service",
            )
        )
        config = {
            "librarian": {
                "corrections": {
                    "fields": {
                        "custom_attr": {"shape": "scalar", "writers": ["enrichment-service"]}
                    },
                    "schema_slots": {"custom_attr": {"propose_amendment": True}},
                }
            }
        }
        # issue athenaeum#978 (S3): retirement now refuses against a store
        # that is not versioned rather than falling back to a silent
        # unlink, so this needs a real git repo to observe the batch retired.
        _git_init(tmp_path)
        ctx = _make_ctx(tmp_path, config)
        _run_correction_phase(ctx)

        pending = wiki / "_pending_questions.md"
        assert pending.exists(), (
            "schema-amendment proposal never reached the pending-questions "
            "surface (§7.2/§5.4)"
        )
        text = pending.read_text()
        assert "schema-amendment" in text
        assert "custom_attr" in text

        ledger = wiki / "_corrections_applied.jsonl"
        record = json.loads(ledger.read_text().splitlines()[0])
        assert record["dispositions"].get("held-schema-proposal") == 1

        # Recorded and terminal on the first pass -- the batch is retired.
        assert not batch_path.exists()


class TestHandoffIdempotency:
    def test_handoff_not_duplicated_when_batch_carries_over_for_other_reason(
        self, tmp_path: Path
    ) -> None:
        """§8.1 regression: a batch carrying BOTH a raised-tier record and an
        escalated record that hits the §10.2 rate cap is NOT retired after
        the first pass (`escalations_recorded=False`), so the SAME
        raised-tier record is recomputed on every subsequent pass. Without
        the `previously_handed_off_refs` guard,
        `write_correction_handoff` is called again each pass, writing a
        duplicate `.md` handoff file for a record already handed over --
        exactly the non-idempotency AC5 forbids ("idempotent on (batch_id,
        sorted correction_id set) across re-runs"). Exactly ONE handoff file
        must exist after two passes.
        """
        wiki = tmp_path / "wiki"
        for uid in ("person-a", "person-b", "person-c"):
            page = _write_page(wiki, f"{uid}.md", {"uid": uid, "type": "person", "name": uid})
            page.write_text(
                page.read_text().replace(
                    f"name: {uid}",
                    f"name: {uid}\ncurrent_title: CTO\n"
                    "field_sources:\n  current_title: 'api:apollo'",
                )
            )
        raw = tmp_path / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        batch_path = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch_path.write_text(
            _batch(
                {
                    # Equal rank (api:), differing value, no comparable date
                    # anywhere -- undated tie -> escalated (§6.2). Three
                    # distinct targets so, with a per-run cap of 1, at least
                    # one is still capped on EVERY pass across two runs (a
                    # 1-per-run budget clears at most 2 of 3 in two passes).
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T05:58:40Z",
                },
                {
                    "record": "correction",
                    "target": {"uid": "person-b"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T05:58:40Z",
                },
                {
                    "record": "correction",
                    "target": {"uid": "person-c"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T05:58:40Z",
                },
                {
                    # Attribute not on the allowlist -> raised-tier (§8).
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "not_allowlisted_attr",
                    "value": "x",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T00:00:00Z",
                },
                submitter="enrichment-service",
            )
        )
        config = {
            "librarian": {
                "corrections": {
                    "fields": {
                        "current_title": {
                            "shape": "scalar",
                            "writers": ["enrichment-service"],
                        }
                    },
                    # A cap of 1/run lets one of the three escalations
                    # record per pass, forcing `escalations_recorded=False`
                    # (and the batch NOT retired) on every pass for at least
                    # two runs -- exactly the "carried over for an unrelated
                    # reason" scenario §8.1's idempotency guard must cover.
                    "max_escalations_per_run": 1,
                }
            }
        }

        _run_correction_phase(_make_ctx(tmp_path, config))
        assert batch_path.exists(), "batch should have carried over, not retired"
        handoff_files_pass_1 = sorted(raw.glob("*.md"))
        assert len(handoff_files_pass_1) == 1

        _run_correction_phase(_make_ctx(tmp_path, config))
        assert batch_path.exists(), "batch should still be carried over after pass 2"
        handoff_files_pass_2 = sorted(raw.glob("*.md"))
        assert len(handoff_files_pass_2) == 1, (
            "handoff file duplicated on a carried-over re-run -- §8.1 "
            "idempotency on (batch_id, sorted correction_id set) was violated"
        )
        assert handoff_files_pass_1 == handoff_files_pass_2


class TestAllowlistRejectionRedaction:
    """athenaeum#1419: a correction rejected for an allowlist reason must not leak its
    value onto any compiled wiki page, and must not accumulate an unbounded
    per-batch "this failed" bullet on the target entity's page either.

    This is a genuine end-to-end regression test, not a unit check on the
    redaction helper: it submits a real correction batch for `emails` (an
    attribute deliberately absent from the allowlist), lets the correction
    phase reject it and write the real `write_correction_handoff` note, and
    then runs the ACTUAL entity-tier compile pass (`athenaeum.librarian.run`)
    against a worst-case "leaky" mocked LLM that echoes verbatim whatever
    text it is shown back into the page it writes -- a positive control: if
    the rejected address ever reaches a compile-tier prompt, this mock
    guarantees it reaches a compiled page too. The test then asserts the
    address is absent from EVERY page under `wiki/`.
    """

    def test_emails_correction_rejected_by_allowlist_never_reaches_compiled_page(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import anthropic as anthropic_mod

        from athenaeum.compiled_exempt import load_exempt

        address = "alice.leak@example.org"

        root = tmp_path / "knowledge"
        root.mkdir()
        wiki = root / "wiki"
        (wiki / "_schema").mkdir(parents=True)
        (wiki / "_schema" / "types.md").write_text(
            "# Types\n\n| Type |\n|------|\n| person |\n| company |\n"
        )
        (wiki / "_schema" / "tags.md").write_text("# Tags\n\n| Tag |\n|-----|\n| active |\n")
        (wiki / "_schema" / "access-levels.md").write_text(
            "# Access\n\n| Level |\n|-------|\n| internal |\n"
        )
        _write_page(wiki, "person-a.md", {"uid": "person-a", "type": "person", "name": "A"})

        raw = root / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        batch_path = raw / "20260904T155314Z-38e5f1b0.jsonl"
        batch_path.write_text(
            _batch(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "add",
                    "field": "emails",
                    "value": address,
                    "source": "api:apollo",
                    "observed_at": "2026-09-04T15:53:14Z",
                },
                submitter="enrichment-service",
            )
        )

        # No "emails" entry at all -- deliberately absent from the allowlist
        # (§6.3), same as production. Empty corrections config is enough to
        # reject every field; no other config needed.
        _git_init(root)

        call_log: list[str] = []

        def _leaky_responder(**kwargs: object) -> MagicMock:
            """Worst-case positive-control LLM double: echoes whatever text
            it is shown straight back into its response. If the rejected
            address ever reaches this call's prompt, it reaches the entity
            it "classifies"/"creates" too -- so a clean wiki afterwards is a
            real assertion about what the pipeline fed the compiler, not an
            artifact of a mock that never looked at its input.
            """
            user_msg = kwargs["messages"][0]["content"]  # type: ignore[index]
            call_log.append(user_msg)
            resp = MagicMock()
            if len(call_log) == 1:
                entity = {
                    "name": "Echoed Handoff Entity",
                    # Deliberately "company", not "person" -- issue athenaeum#1183
                    # refuses any LLM full-page (re)write for a `person` target
                    # regardless of this issue's fix, which would make a
                    # `person`-typed positive control fail for an unrelated
                    # reason and mask what this test is actually checking.
                    "entity_type": "company",
                    "tags": [],
                    "access": "internal",
                    "observations": user_msg,
                }
                resp.content = [MagicMock(text=json.dumps([entity]))]
            else:
                resp.content = [MagicMock(text=f"# Echoed Handoff Entity\n\n{user_msg}\n")]
            return resp

        mock_client = MagicMock()
        mock_client.messages.create.side_effect = _leaky_responder
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")

        rc = run(facade_for(root), max_runtime=30)
        assert rc == 0

        # The batch was rejected at tier 0 (attribute not on the allowlist)
        # and a handoff note was written.
        handoff_files = sorted(raw.glob("*.md"))
        assert len(handoff_files) == 1, "expected exactly one handoff note"
        handoff_text = handoff_files[0].read_text()
        assert "emails" in handoff_text
        assert "attribute not on the allowlist" in handoff_text
        assert "ref=" in handoff_text
        # AC1 (note-level): the note itself never quotes the rejected value.
        assert address not in handoff_text

        # AC3 mechanism: the handoff note is marked compiled-exempt, so
        # discovery never offers it to the reasoning tiers -- this is what
        # actually bounds the accumulation (redaction alone would still add
        # one non-PII bullet per rejected batch, forever).
        with scratch_store(root) as exempt_store:
            exempt_refs = load_exempt(exempt_store)
        assert f"enrichment-service/{handoff_files[0].name}" in exempt_refs

        # The leaky positive-control LLM was never even invoked with this
        # content -- the exemption kept it out of every compile-tier prompt.
        assert call_log == [], (
            "the handoff note reached an LLM prompt -- compiled-exempt "
            "marking did not take effect (AC1/AC3 mechanism failed)"
        )

        # AC1 (compiled-surface, the actual end-to-end claim): the address
        # is absent from EVERY compiled wiki page body or frontmatter,
        # regardless of which page it might have landed on.
        wiki_pages = [p for p in wiki.rglob("*.md") if "_schema" not in p.parts]
        assert wiki_pages, "expected at least the seeded person-a.md page"
        for page in wiki_pages:
            text = page.read_text()
            assert address not in text, f"leaked address found in {page}"

        # The ledger holds neither the value nor any id derived from it.
        # With no vault configured, the line records only that a value was
        # withheld and stored nowhere.
        ledger_path = wiki / "_corrections_applied.jsonl"
        assert ledger_path.exists()
        ledger_text = ledger_path.read_text()
        assert address not in ledger_text
        assert "redacted_correction_payloads" not in ledger_text
        ledger_records = [json.loads(line) for line in ledger_text.splitlines()]
        withheld = [w for record in ledger_records for w in record.get("withheld", [])]
        assert withheld == [{"ref": 0, "stored": "nowhere"}]
        assert "value withheld; not recorded: no vault is configured" in handoff_text


class TestFreshBatchesAreNotStarvedByParkedRetries:
    """athenaeum#3897: a parked retry that spends the phase's runtime share must
    not make every fresh batch carry over, run after run."""

    _CONFIG = {
        "librarian": {
            "corrections": {
                "fields": {"backlinks": {"shape": "list", "writers": ["graph-writer"]}},
                "runtime_share": 0.0001,  # 0.36 s of a 3600 s run
            }
        }
    }

    @staticmethod
    def _record(value: str, target: dict | None = None) -> dict:
        return {
            "record": "correction",
            "target": target or {"uid": "person-a"},
            "op": "add",
            "field": "backlinks",
            "value": value,
            "source": "script:graph-writer",
            "observed_at": "2026-12-01T03:00:00Z",
        }

    def _write_batch(self, tmp_path: Path, stamp: str, *records: dict) -> None:
        raw = tmp_path / "raw" / "graph-writer"
        raw.mkdir(parents=True, exist_ok=True)
        batch_id = f"{stamp}-1a2b3c4d"
        (raw / f"{batch_id}.jsonl").write_text(
            _batch(*records, batch_id=batch_id, created_at="2026-12-01T03:00:00Z")
        )

    def test_new_batch_after_an_applied_one_is_applied_despite_a_slow_parked_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import time

        import athenaeum.corrections as corrections_mod

        _write_page(tmp_path / "wiki", "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        # Earlier applied batch, plus one record that parks (no page owns the handle).
        self._write_batch(
            tmp_path,
            "20261201T030000Z",
            self._record("c1"),
            self._record("c0", {"type": "person", "handle": {"email": "nobody@example.org"}}),
        )
        _git_init(tmp_path)
        first = _make_ctx(tmp_path, self._CONFIG)
        _run_correction_phase(first)
        assert first.corrections_summary["dispositions"].get("applied") == 1
        assert (tmp_path / "wiki" / "_corrections_parked.json").exists()

        # A parked retry re-resolves against the whole corpus: model it as slower
        # than the phase's whole runtime share.
        real = corrections_mod.process_correction_record

        def _slow_retry(*args, **kwargs):
            time.sleep(0.6)
            return real(*args, **kwargs)

        monkeypatch.setattr(corrections_mod, "process_correction_record", _slow_retry)

        self._write_batch(tmp_path, "20261203T030000Z", self._record("c2"))
        second = _make_ctx(tmp_path, self._CONFIG)
        second.run_deadline = time.monotonic() + 3600
        _run_correction_phase(second)

        summary = second.corrections_summary
        assert summary["batches_processed"] == 1, summary
        assert summary["batches_carried_over"] == 0, summary
        assert summary["dispositions"].get("applied") == 1, summary
        page_text = (tmp_path / "wiki" / "p.md").read_text()
        assert "c2" in page_text

    def test_carried_over_backlog_drains_one_run_at_a_time_without_a_manual_step(
        self, tmp_path: Path
    ) -> None:
        _write_page(tmp_path / "wiki", "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        for day in ("02", "03", "04"):
            self._write_batch(tmp_path, f"202612{day}T030000Z", self._record(f"v{day}"))
        _git_init(tmp_path)
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"backlinks": {"shape": "list", "writers": ["graph-writer"]}},
                    "max_records_per_run": 1,
                }
            }
        }
        carried = []
        for _ in range(3):
            ctx = _make_ctx(tmp_path, config)
            _run_correction_phase(ctx)
            carried.append(ctx.corrections_summary["batches_carried_over"])
        assert carried == [2, 1, 0]
        assert not list((tmp_path / "raw").rglob("*.jsonl"))


class TestCorrectionBacklogVisibility:
    """athenaeum#3995: a backlog that grows run after run is warned about, not silent."""

    _CONFIG = {
        "librarian": {
            "corrections": {
                "fields": {"backlinks": {"shape": "list", "writers": ["graph-writer"]}},
                "max_records_per_run": 1,
            }
        }
    }

    def _two_batches(self, tmp_path: Path) -> None:
        _write_page(tmp_path / "wiki", "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        raw = tmp_path / "raw" / "graph-writer"
        raw.mkdir(parents=True)
        for stamp, value in (("20261201T030000Z", "c1"), ("20261202T030000Z", "c2")):
            batch_id = f"{stamp}-1a2b3c4d"
            (raw / f"{batch_id}.jsonl").write_text(
                _batch(
                    {
                        "record": "correction",
                        "target": {"uid": "person-a"},
                        "op": "add",
                        "field": "backlinks",
                        "value": value,
                        "source": "script:graph-writer",
                        "observed_at": "2026-12-01T03:00:00Z",
                    },
                    batch_id=batch_id,
                )
            )
        _git_init(tmp_path)

    @pytest.mark.parametrize("streak, warned", [(3, True), (2, False)])
    def test_warns_once_the_growth_streak_reaches_the_threshold(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        streak: int,
        warned: bool,
    ) -> None:
        from athenaeum.run_summary_log import CORRECTIONS_BACKLOG_ALERT_PREFIX

        self._two_batches(tmp_path)
        seen: list[int] = []

        def _streak(carried: int) -> int:
            seen.append(carried)
            return streak

        monkeypatch.setattr(librarian_mod, "read_corrections_backlog_growth_streak", _streak)
        ctx = _make_ctx(tmp_path, self._CONFIG)
        ctx.run_profile = []
        with caplog.at_level("WARNING", logger="athenaeum.librarian"):
            _run_correction_phase(ctx)

        assert seen == [1]
        assert ("correction", 0.0, {"reason": "completed", "processed": 1, "carried_over": 1}) in (
            ctx.run_profile
        )
        alerts = [r for r in caplog.records if CORRECTIONS_BACKLOG_ALERT_PREFIX in r.getMessage()]
        assert bool(alerts) is warned

    def test_the_ledger_record_carries_the_counts_the_streak_reads(
        self, tmp_path: Path
    ) -> None:
        from athenaeum.run_summary_log import (
            build_run_summary_ledger_record,
            corrections_carried_in_record,
        )

        self._two_batches(tmp_path)
        ctx = _make_ctx(tmp_path, self._CONFIG)
        ctx.run_profile = []
        _run_correction_phase(ctx)
        record = json.loads(json.dumps(build_run_summary_ledger_record(ctx.run_profile)))
        assert corrections_carried_in_record(record) == 1
