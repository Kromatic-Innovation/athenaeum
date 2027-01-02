# SPDX-License-Identifier: Apache-2.0
"""Tests for athenaeum.corrections (issue athenaeum#797, slices 1-4 of the
field-correction fast path, docs/design/field-corrections.md).
"""

from __future__ import annotations

import json
import subprocess
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from athenaeum import pii, pii_attribution, storage
from athenaeum.corrections import (
    BatchOutcome,
    CorrectionRecordResult,
    SurfaceRecordIndexes,
    TargetResolution,
    _retire_batch,
    build_ledger_record,
    compute_correction_id,
    decide_verdict,
    find_correction_batches,
    hoist_record,
    load_parked_corrections,
    order_batches_by_source,
    previously_handed_off_refs,
    process_batch_file,
    process_correction_record,
    resolve_target,
    resolve_target_for_apply,
    retire_batch,
    run_correction_phase,
    run_trust_dryrun,
    write_correction_handoff,
)
from athenaeum.corrections_envelope import parse_batch_envelope
from athenaeum.corrections_registry import load_registry
from athenaeum.models import EntityIndex, parse_frontmatter
from athenaeum.rules import CorrectionSpec, build_correction_record
from athenaeum.storage import (
    content_reader_for,
    facade_for,
    has_raw_hold,
)
from athenaeum.transcript_receipts import ReceiptEntry, ledger_dir
from athenaeum.trust_graph import TrustGraphConfigError, parse_edge
from tests.environ_support import child_environ
from tests.reader_support import reader_over
from tests.store_support import unopened_store, wiki_index

# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


# athenaeum#3170: nothing is private unless declared; these tests declare the contact fields.
_CF = ["emails", "phones", "former_emails", "alt_emails"]

def _store(root: Path, config: dict[str, Any] | None = None) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root, config)


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=str(root), capture_output=True, text=True, check=True
    )


def _git_init(root: Path) -> None:
    _git(root, "init", "-b", "develop")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Corrections Test")


def _write_page(wiki: Path, filename: str, meta: dict, body: str = "Body.\n") -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    page = wiki / filename
    lines = ["---"]
    for k, v in meta.items():
        if isinstance(v, list):
            lines.append(f"{k}:")
            for item in v:
                lines.append(f"  - {item}")
        elif isinstance(v, dict):
            lines.append(f"{k}:")
            for kk, vv in v.items():
                lines.append(f"  {kk}: {vv!r}")
        else:
            lines.append(f"{k}: {v}")
    lines.append("---")
    page.write_text("\n".join(lines) + f"\n\n# {meta.get('name')}\n\n{body}", encoding="utf-8")
    return page


def _envelope(**overrides) -> dict:
    env = {
        "record": "batch",
        "schema_version": 1,
        "submitter": "delivery-monitor",
        "batch_id": "20260806T140211Z-9f3ac1d2",
        "created_at": "2026-08-06T14:02:11Z",
        "defaults": {},
    }
    env.update(overrides)
    return env


def _fields_config(**fields) -> dict:
    return {"librarian": {"corrections": {"fields": fields}}}


def _with_trust(base_config: dict, *, enabled: bool, edges: list[dict] | None = None) -> dict:
    """Overlay `librarian.source_trust_enabled`/`source_trust_edges` onto an
    existing `_fields_config(...)`-shaped config dict (issue athenaeum#2331,
    TG3), WITHOUT disturbing the existing `librarian.corrections.fields`
    sibling key the base config carries."""
    cfg = dict(base_config)
    librarian = dict(cfg.get("librarian") or {})
    librarian["source_trust_enabled"] = enabled
    librarian["source_trust_edges"] = edges if edges is not None else []
    cfg["librarian"] = librarian
    return cfg


# ---------------------------------------------------------------------------
# §3.1 envelope (light coverage -- the heavy discovery-shape coverage lives
# in tests/test_librarian.py::TestDiscoverRawFilesCorrections)
# ---------------------------------------------------------------------------


class TestParseBatchEnvelope:
    def test_valid(self) -> None:
        line = json.dumps(_envelope())
        assert parse_batch_envelope(line) is not None

    def test_unknown_schema_version(self) -> None:
        line = json.dumps(_envelope(schema_version=7))
        assert parse_batch_envelope(line) is None

    def test_not_json(self) -> None:
        assert parse_batch_envelope("not json") is None

    def test_wrong_record(self) -> None:
        line = json.dumps({"record": "note"})
        assert parse_batch_envelope(line) is None


# ---------------------------------------------------------------------------
# §5.2 correction_id -- post-hoist hashing
# ---------------------------------------------------------------------------


class TestCorrectionId:
    def test_inline_and_defaulted_records_hash_identically(self) -> None:
        """An inlined record and one inheriting op/field from envelope
        defaults must produce the SAME correction_id -- the core AC."""
        defaults = {"op": "add", "field": "backlinks", "source": "script:x"}
        inline_record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "add",
            "field": "backlinks",
            "value": "company-b",
            "source": "script:x",
            "observed_at": "2026-08-06T03:00:00Z",
        }
        defaulted_record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "value": "company-b",
            "observed_at": "2026-08-06T03:00:00Z",
        }
        eff_inline = hoist_record(inline_record, defaults)
        eff_defaulted = hoist_record(defaulted_record, defaults)
        id_inline = compute_correction_id(
            schema_version=1,
            target=eff_inline["target"],
            op=eff_inline["op"],
            field_name=eff_inline["field"],
            value=eff_inline["value"],
        )
        id_defaulted = compute_correction_id(
            schema_version=1,
            target=eff_defaulted["target"],
            op=eff_defaulted["op"],
            field_name=eff_defaulted["field"],
            value=eff_defaulted["value"],
        )
        assert id_inline == id_defaulted

    def test_source_and_observed_at_excluded(self) -> None:
        id_a = compute_correction_id(
            schema_version=1, target={"uid": "x"}, op="set", field_name="f", value="v"
        )
        id_b = compute_correction_id(
            schema_version=1, target={"uid": "x"}, op="set", field_name="f", value="v"
        )
        assert id_a == id_b


# ---------------------------------------------------------------------------
# §3.3 target resolution
# ---------------------------------------------------------------------------


class TestResolveTarget:
    def test_by_uid(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        path = resolve_target({"uid": "person-a"}, index=index, registry_entities={})
        assert path is not None
        assert path.name == "p.md"

    def test_by_type_and_name(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "Alex Doe"})
        index = wiki_index(wiki, reader=content_reader)
        path = resolve_target(
            {"type": "person", "name": "Alex Doe"}, index=index, registry_entities={}
        )
        assert path is not None

    def test_cross_type_rejected(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "Alex Doe"})
        index = wiki_index(wiki, reader=content_reader)
        path = resolve_target(
            {"type": "company", "name": "Alex Doe"}, index=index, registry_entities={}
        )
        assert path is None

    def test_zero_matches_returns_none(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        assert resolve_target({"uid": "no-such"}, index=index, registry_entities={}) is None

    def test_handle_resolution(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "Alex Doe"})
        index = wiki_index(wiki, reader=content_reader)
        registry = {"person-a": {"type": "person", "handles": {"alt_emails": ["alex@example.org"]}}}
        path = resolve_target(
            {"type": "person", "handle": {"alt_emails": "alex@example.org"}},
            index=index,
            registry_entities=registry,
        )
        assert path is not None

    def test_handle_ambiguous_returns_none(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "a.md", {"uid": "person-a", "type": "person", "name": "A"})
        _write_page(wiki, "b.md", {"uid": "person-b", "type": "person", "name": "B"})
        index = wiki_index(wiki, reader=content_reader)
        registry = {
            "person-a": {"type": "person", "handles": {"alt_emails": ["x@example.org"]}},
            "person-b": {"type": "person", "handles": {"alt_emails": ["x@example.org"]}},
        }
        path = resolve_target(
            {"type": "person", "handle": {"alt_emails": "x@example.org"}},
            index=index,
            registry_entities=registry,
        )
        assert path is None

    def test_handle_key_not_in_allowlist_returns_none(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        path = resolve_target(
            {"type": "person", "handle": {"not_a_real_key": "x"}},
            index=index,
            registry_entities={},
        )
        assert path is None

    def test_handle_resolution_apollo_organization_id(self, tmp_path: Path, content_reader) -> None:
        """issue athenaeum#874: a provider-keyed company correction target
        resolves through registry.json on `apollo_organization_id`."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "c.md", {"uid": "company-acme", "type": "company", "name": "Acme"})
        index = wiki_index(wiki, reader=content_reader)
        registry = {
            "company-acme": {
                "type": "company",
                "handles": {"apollo_organization_id": "5f1a2b3c"},
            }
        }
        path = resolve_target(
            {"type": "company", "handle": {"apollo_organization_id": "5f1a2b3c"}},
            index=index,
            registry_entities=registry,
        )
        assert path is not None
        assert path.name == "c.md"


# ---------------------------------------------------------------------------
# §3.3 create branch (issue athenaeum#865) -- resolve_target_for_apply's
# decision table in isolation, before any write path is involved.
# ---------------------------------------------------------------------------


class TestResolveTargetForApply:
    def test_existing_match_passes_through(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        resolution = resolve_target_for_apply(
            {"uid": "person-a"}, index=index, registry_entities={}
        )
        assert resolution.kind == "existing"
        assert resolution.path is not None and resolution.path.name == "p.md"

    def test_zero_match_handle_is_creatable(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        resolution = resolve_target_for_apply(
            {"type": "company", "handle": {"domains": "acme.example"}},
            index=index,
            registry_entities={},
        )
        assert resolution == TargetResolution(
            kind="creatable",
            entity_type="company",
            handle_key="domains",
            handle_value="acme.example",
        )

    def test_zero_match_uid_stays_unresolvable(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        resolution = resolve_target_for_apply(
            {"uid": "no-such"}, index=index, registry_entities={}
        )
        assert resolution.kind == "unresolvable"

    def test_zero_match_type_name_stays_unresolvable(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        resolution = resolve_target_for_apply(
            {"type": "company", "name": "Acme Inc"}, index=index, registry_entities={}
        )
        assert resolution.kind == "unresolvable"

    def test_ambiguous_handle_stays_unresolvable(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "a.md", {"uid": "company-a", "type": "company", "name": "A"})
        _write_page(wiki, "b.md", {"uid": "company-b", "type": "company", "name": "B"})
        index = wiki_index(wiki, reader=content_reader)
        registry = {
            "company-a": {"type": "company", "handles": {"domains": ["acme.example"]}},
            "company-b": {"type": "company", "handles": {"domains": ["acme.example"]}},
        }
        resolution = resolve_target_for_apply(
            {"type": "company", "handle": {"domains": "acme.example"}},
            index=index,
            registry_entities=registry,
        )
        assert resolution.kind == "unresolvable"

    def test_missing_type_stays_unresolvable(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        resolution = resolve_target_for_apply(
            {"handle": {"domains": "acme.example"}}, index=index, registry_entities={}
        )
        assert resolution.kind == "unresolvable"

    def test_blank_type_stays_unresolvable(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        resolution = resolve_target_for_apply(
            {"type": "  ", "handle": {"domains": "acme.example"}},
            index=index,
            registry_entities={},
        )
        assert resolution.kind == "unresolvable"

    def test_handle_key_not_in_allowlist_stays_unresolvable(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        resolution = resolve_target_for_apply(
            {"type": "company", "handle": {"not_a_real_key": "x"}},
            index=index,
            registry_entities={},
        )
        assert resolution.kind == "unresolvable"


# ---------------------------------------------------------------------------
# §6.3 allowlist empty by default
# ---------------------------------------------------------------------------


class TestAllowlistEmptyByDefault:
    def test_no_config_raises_tier(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        raw_record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "current_title",
            "value": "VP Engineering",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            raw_record,
            _envelope(),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=None,
        )
        assert result.disposition == "raised-tier"
        assert "allowlist" in result.reason


# ---------------------------------------------------------------------------
# §4/§5.1/§6.2 the applier -- scalar set, delta gate, precedence
# ---------------------------------------------------------------------------


class TestScalarSetApplier:
    def _config(self) -> dict:
        return _fields_config(
            current_title={"shape": "scalar", "writers": ["enrichment-service"]}
        )

    def _record(self, **overrides) -> dict:
        rec = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "current_title",
            "value": "VP Engineering",
            "source": "api:enrichment-vendor",
            "observed_at": "2026-08-06T05:58:40Z",
        }
        rec.update(overrides)
        return rec

    def test_applies_and_writes_field_sources(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="enrichment-service"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        text = page.read_text()
        assert "current_title: VP Engineering" in text
        assert "api:enrichment-vendor" in text

    def test_reapply_is_byte_for_byte_noop(self, tmp_path: Path, content_reader) -> None:
        """Re-applying the same batch must be byte-for-byte a no-op --
        no rewrite, no `updated` bump."""
        wiki = tmp_path / "wiki"
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        cfg = self._config()
        envelope = _envelope(submitter="enrichment-service")
        first = process_correction_record(
            self._record(),
            envelope,
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert first.disposition == "applied"
        after_first = page.read_text()

        second = process_correction_record(
            self._record(),
            envelope,
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert second.disposition == "noop"
        assert page.read_text() == after_first

    def test_lower_precedence_defers(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(
            wiki,
            "p.md",
            {"uid": "person-a", "type": "person", "name": "A", "current_title": "CTO"},
        )
        page.write_text(
            page.read_text().replace(
                "current_title: CTO",
                "current_title: CTO\nfield_sources:\n  current_title: 'user:conv-1'",
            )
        )
        index = wiki_index(wiki, reader=content_reader)
        before = page.read_text()
        result = process_correction_record(
            self._record(),
            _envelope(submitter="enrichment-service"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "deferred-lower-precedence"
        assert page.read_text() == before

    def test_absent_field_fills_despite_higher_ranked_page_source(
        self, tmp_path: Path, content_reader
    ) -> None:
        """§6.2 arbitrates between an incoming claim and an INCUMBENT one. A
        field no one has ever set has no incumbent, so a lower-ranked source
        fills it rather than deferring -- the same reading §4 already gives
        `op: add` on a list ("new value, not a conflict").

        The page-level `source:` here is `user:` (rank 1), which outranks the
        correction's `api:` (rank 3). That must NOT defer: the page-level
        source is the attribution of the page's OWN fields, not a standing
        claim about a field it never carried. Contrast
        `test_lower_precedence_defers` above, where `user:` attribution sits on
        the field being written and the correction is correctly refused.
        """
        wiki = tmp_path / "wiki"
        page = _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "source": "user:conv-1",
            },
        )
        result = process_correction_record(
            self._record(),
            _envelope(submitter="enrichment-service"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert "current_title: VP Engineering" in page.read_text()

    def test_absent_field_fills_despite_newer_page_updated_stamp(
        self, tmp_path: Path, content_reader
    ) -> None:
        """The equal-rank branch of the same rule (issue athenaeum#865).

        Equal ranks send §6.2 to its `observed_at` tie-break, which compares
        against the page's `updated:` stamp. With the page stamped far later
        than the correction was observed, an absent field would lose that
        tie-break and defer -- despite there being no incumbent value to lose
        to. This is the shape that made the tier-0 create path's AC 3 (create
        and update are one path) unreachable: a freshly created page is always
        stamped `updated: <today>`, so the batch that created it lost to it.
        """
        wiki = tmp_path / "wiki"
        page = _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "source": "api:enrichment-vendor",  # equal rank to the incoming
                "updated": "2030-01-01",  # far newer than the record's observed_at
            },
        )
        result = process_correction_record(
            self._record(),
            _envelope(submitter="enrichment-service"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert "current_title: VP Engineering" in page.read_text()

    def test_unparseable_source_raises_tier_not_rank_9(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        result = process_correction_record(
            self._record(source="not-a-valid-source-shape!!"),
            _envelope(submitter="enrichment-service"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "raised-tier"
        assert "source" in result.reason

    def test_writer_not_permitted_raises_tier(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="some-other-writer"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "raised-tier"
        assert "not permitted" in result.reason

    def test_target_unresolved_raises_tier(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        result = process_correction_record(
            self._record(target={"uid": "does-not-exist"}),
            _envelope(submitter="enrichment-service"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "raised-tier"

    def test_bad_op_for_scalar_raises_tier(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        result = process_correction_record(
            self._record(op="add"),
            _envelope(submitter="enrichment-service"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "raised-tier"

    def test_unknown_key_raises_tier(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        record = self._record()
        record["typo_key"] = "oops"
        result = process_correction_record(
            record,
            _envelope(submitter="enrichment-service"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "raised-tier"
        assert "unknown key" in result.reason


# ---------------------------------------------------------------------------
# §3.3/§4/§5/§7/§8 tier-0 create-by-handle (issue athenaeum#865): a handle
# target with zero matches creates instead of raising, through the SAME
# applier path an update takes.
# ---------------------------------------------------------------------------


class TestCreateByHandle:
    def _envelope(self, **overrides: object) -> dict:
        return _envelope(submitter="employer-feed", **overrides)

    def test_create_when_absent(self, tmp_path: Path, content_reader) -> None:
        """Handle target, zero matches -> entity created, carrying the key
        and its provenance."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        index = wiki_index(wiki, reader=content_reader)
        registry: dict = {}
        cfg = _fields_config(
            industry={"shape": "scalar", "writers": ["employer-feed"]},
        )
        record = {
            "record": "correction",
            "target": {"type": "company", "handle": {"domains": "acme.example"}},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=index,
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert result.disposition == "applied"
        pages = list(wiki.glob("*.md"))
        assert len(pages) == 1
        meta, _ = parse_frontmatter(pages[0].read_text())
        assert meta["type"] == "company"
        assert meta["domains"] == ["acme.example"]
        assert meta["industry"] == "Software"
        assert meta["field_sources"]["domains"] == [
            {"value": "acme.example", "source": "api:apollo"}
        ]
        assert meta["field_sources"]["industry"] == "api:apollo"
        uid = meta["uid"]
        assert uid  # minted
        # in-run registry view updated so a later record can resolve to it
        assert registry[uid]["handles"]["domains"] == ["acme.example"]
        # AC 5: a human can see where it came from.
        assert meta["source"] == "api:apollo"

    def test_create_field_equals_handle_key_no_duplicate(
        self, tmp_path: Path, content_reader
    ) -> None:
        """The record's own field IS the handle key (the simplest possible
        create -- the correction both keys resolution AND asserts the
        handle value). The entity is still created and reported
        `applied`, not `noop`, and the value is not duplicated."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        index = wiki_index(wiki, reader=content_reader)
        cfg = _fields_config(domains={"shape": "list", "writers": ["employer-feed"]})
        record = {
            "record": "correction",
            "target": {"type": "company", "handle": {"domains": "acme.example"}},
            "op": "add",
            "field": "domains",
            "value": "acme.example",
            "source": "script:employer-feed",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert result.disposition == "applied"
        pages = list(wiki.glob("*.md"))
        assert len(pages) == 1
        meta, _ = parse_frontmatter(pages[0].read_text())
        assert meta["domains"] == ["acme.example"]  # not duplicated
        assert meta["field_sources"]["domains"] == [
            {"value": "acme.example", "source": "script:employer-feed"}
        ]

    def test_idempotent_resubmit_same_batch_twice(self, tmp_path: Path, content_reader) -> None:
        """AC: submitting the same batch twice yields one entity; the
        second pass is a delta-gated no-op, byte-for-byte stable."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        registry: dict = {}
        cfg = _fields_config(industry={"shape": "scalar", "writers": ["employer-feed"]})
        record = {
            "record": "correction",
            "target": {"type": "company", "handle": {"domains": "acme.example"}},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        env = self._envelope()

        first = process_correction_record(
            record,
            env,
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert first.disposition == "applied"
        pages = list(wiki.glob("*.md"))
        assert len(pages) == 1
        after_first = pages[0].read_text()

        # Re-submit: a fresh EntityIndex (as a fresh process would build by
        # re-scanning the wiki tree), the SAME registry view a single
        # correction-phase run holds (see the athenaeum#865 completion
        # report for why cross-run staleness of registry.json itself is
        # out of scope).
        second = process_correction_record(
            record,
            env,
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert second.disposition == "noop"
        pages_after = list(wiki.glob("*.md"))
        assert len(pages_after) == 1
        assert pages_after[0].read_text() == after_first

    def test_update_existing_created_earlier(self, tmp_path: Path, content_reader) -> None:
        """AC: a subsequent batch carrying the same key updates the entity
        created earlier -- create and update are one path."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        registry: dict = {}
        cfg = _fields_config(
            industry={"shape": "scalar", "writers": ["employer-feed"]},
            employee_count={"shape": "scalar", "writers": ["employer-feed"]},
        )
        target = {"type": "company", "handle": {"domains": "acme.example"}}
        env = self._envelope()

        create_record = {
            "record": "correction",
            "target": target,
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        first = process_correction_record(
            create_record,
            env,
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert first.disposition == "applied"
        assert len(list(wiki.glob("*.md"))) == 1

        update_record = {
            "record": "correction",
            "target": target,
            "op": "set",
            "field": "employee_count",
            "value": "500",
            "source": "api:apollo",
            "observed_at": "2026-08-07T00:00:00Z",
        }
        second = process_correction_record(
            update_record,
            env,
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert second.disposition == "applied"
        pages = list(wiki.glob("*.md"))
        assert len(pages) == 1  # still one entity, not a second create
        meta, _ = parse_frontmatter(pages[0].read_text())
        assert meta["industry"] == "Software"  # earlier field preserved
        assert meta["employee_count"] == "500"  # new field applied
        assert second.entity_path == first.entity_path  # same page, not a new one

    def test_create_by_apollo_organization_id_then_update(
        self, tmp_path: Path, content_reader
    ) -> None:
        """issue athenaeum#874: a zero-match `apollo_organization_id` handle
        target creates the company at tier 0 (the athenaeum#865 path), and a
        second submission carrying the same key updates that page rather
        than creating a duplicate."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        registry: dict = {}
        cfg = _fields_config(
            industry={"shape": "scalar", "writers": ["employer-feed"]},
            employee_count={"shape": "scalar", "writers": ["employer-feed"]},
        )
        target = {"type": "company", "handle": {"apollo_organization_id": "5f1a2b3c"}}
        env = self._envelope()

        create_record = {
            "record": "correction",
            "target": target,
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        first = process_correction_record(
            create_record,
            env,
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert first.disposition == "applied"
        pages = list(wiki.glob("*.md"))
        assert len(pages) == 1
        meta, _ = parse_frontmatter(pages[0].read_text())
        assert meta["apollo_organization_id"] == "5f1a2b3c"
        assert meta["field_sources"]["apollo_organization_id"] == "api:apollo"
        uid = meta["uid"]
        assert registry[uid]["handles"]["apollo_organization_id"] == "5f1a2b3c"

        update_record = {
            "record": "correction",
            "target": target,
            "op": "set",
            "field": "employee_count",
            "value": "500",
            "source": "api:apollo",
            "observed_at": "2026-08-07T00:00:00Z",
        }
        second = process_correction_record(
            update_record,
            env,
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert second.disposition == "applied"
        pages = list(wiki.glob("*.md"))
        assert len(pages) == 1  # still one entity, not a second create
        meta, _ = parse_frontmatter(pages[0].read_text())
        assert meta["industry"] == "Software"  # earlier field preserved
        assert meta["employee_count"] == "500"  # new field applied
        assert second.entity_path == first.entity_path  # same page, not a new one

    def test_no_key_no_create_uid_target(self, tmp_path: Path, content_reader) -> None:
        """AC: no external key, behavior unchanged -- an unresolvable uid
        target still raises a tier. No name-only creation."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        index = wiki_index(wiki, reader=content_reader)
        cfg = _fields_config(industry={"shape": "scalar", "writers": ["employer-feed"]})
        record = {
            "record": "correction",
            "target": {"uid": "does-not-exist"},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert result.disposition == "raised-tier"
        assert list(wiki.glob("*.md")) == []

    def test_no_key_no_create_type_name_target(self, tmp_path: Path, content_reader) -> None:
        """AC: no name-only creation -- a {type,name} target that resolves
        to nothing still raises, never creates."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        index = wiki_index(wiki, reader=content_reader)
        cfg = _fields_config(industry={"shape": "scalar", "writers": ["employer-feed"]})
        record = {
            "record": "correction",
            "target": {"type": "company", "name": "Acme Inc"},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert result.disposition == "raised-tier"
        assert list(wiki.glob("*.md")) == []

    def test_ambiguous_handle_still_raises(self, tmp_path: Path, content_reader) -> None:
        """A handle resolving to >1 entity still raises -- creating here
        would manufacture a duplicate for an entity that already exists."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "a.md", {"uid": "company-a", "type": "company", "name": "A"})
        _write_page(wiki, "b.md", {"uid": "company-b", "type": "company", "name": "B"})
        index = wiki_index(wiki, reader=content_reader)
        registry = {
            "company-a": {"type": "company", "handles": {"domains": ["acme.example"]}},
            "company-b": {"type": "company", "handles": {"domains": ["acme.example"]}},
        }
        cfg = _fields_config(industry={"shape": "scalar", "writers": ["employer-feed"]})
        record = {
            "record": "correction",
            "target": {"type": "company", "handle": {"domains": "acme.example"}},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=index,
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert result.disposition == "raised-tier"
        assert len(list(wiki.glob("*.md"))) == 2  # unchanged, no third page

    def test_missing_type_on_handle_target_raises(self, tmp_path: Path, content_reader) -> None:
        """A handle target with no declared type cannot create -- the
        submitter must say what kind of entity to make."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        index = wiki_index(wiki, reader=content_reader)
        cfg = _fields_config(industry={"shape": "scalar", "writers": ["employer-feed"]})
        record = {
            "record": "correction",
            "target": {"handle": {"domains": "acme.example"}},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert result.disposition == "raised-tier"
        assert list(wiki.glob("*.md")) == []

    def test_schema_invalid_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """A create that would violate the schema raises a tier; nothing
        is written."""

        class _Probe(BaseModel):
            x: int

        try:
            _Probe.model_validate({"x": "not-an-int"})
        except PydanticValidationError as exc:
            boom = exc
        else:  # pragma: no cover - defensive
            raise AssertionError("expected a ValidationError")

        def _always_fail(meta: dict, **_kwargs: object) -> None:
            raise boom

        monkeypatch.setattr("athenaeum.corrections.validate_wiki_meta", _always_fail)

        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        index = wiki_index(wiki, reader=content_reader)
        cfg = _fields_config(industry={"shape": "scalar", "writers": ["employer-feed"]})
        record = {
            "record": "correction",
            "target": {"type": "company", "handle": {"domains": "acme.example"}},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert result.disposition == "raised-tier"
        assert "schema" in result.reason.lower()
        assert list(wiki.glob("*.md")) == []

    def test_same_run_second_record_resolves_created_page(
        self, tmp_path: Path, content_reader
    ) -> None:
        """athenaeum#865 same-run hole: the registry snapshot is loaded once
        per `process_batch_file` call. A second record in the SAME batch,
        keyed on the same handle as the first, must resolve to the page
        the first record just created -- not create a second page."""
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        index = wiki_index(wiki, reader=content_reader)
        env = self._envelope()
        cfg = _fields_config(
            domains={"shape": "list", "writers": ["employer-feed"]},
            industry={"shape": "scalar", "writers": ["employer-feed"]},
        )
        lines = [
            json.dumps(env),
            json.dumps(
                {
                    "record": "correction",
                    "target": {"type": "company", "handle": {"domains": "acme.example"}},
                    "op": "add",
                    "field": "domains",
                    "value": "acme.example",
                    "source": "script:employer-feed",
                    "observed_at": "2026-08-06T00:00:00Z",
                }
            ),
            json.dumps(
                {
                    "record": "correction",
                    "target": {"type": "company", "handle": {"domains": "acme.example"}},
                    "op": "set",
                    "field": "industry",
                    "value": "Software",
                    "source": "script:employer-feed",
                    "observed_at": "2026-08-06T00:00:00Z",
                }
            ),
        ]
        batch_path = tmp_path / "raw" / "employer-feed" / "b.jsonl"
        batch_path.parent.mkdir(parents=True)
        batch_path.write_text("\n".join(lines) + "\n")

        outcome = process_batch_file(
            batch_path,
            env,
            "employer-feed",
            index=index,
            store=_store(tmp_path),
            config=cfg,
            registry_entities={},
        )
        assert [r.disposition for r in outcome.results] == ["applied", "applied"]
        pages = list(wiki.glob("*.md"))
        assert len(pages) == 1  # NOT two pages from one batch
        meta, _ = parse_frontmatter(pages[0].read_text())
        assert meta["domains"] == ["acme.example"]
        assert meta["industry"] == "Software"

    def test_dry_run_agrees_with_real_run_same_run_create_then_update(
        self, tmp_path: Path, content_reader
    ) -> None:
        """issue athenaeum#873: a `dry_run` batch that CREATES an entity (the
        athenaeum#865 tier-0 create-by-handle path) must preview the SAME
        outcome the real run produces -- one entity previewed, not two.
        `process_correction_record`'s create branch used to update the
        in-run `registry_entities` view (and `index`) only on the
        NON-dry-run path, so a second record in the same dry-run batch,
        keyed on the same handle as the first, did not resolve to the
        entity the first record notionally created and took the create
        branch again, minting a second `uid`.

        This test runs the IDENTICAL two-record batch (one `add domains`,
        one `set industry`, both keyed on ``handle: {domains:
        acme.example}`` -- mirroring
        ``test_same_run_second_record_resolves_created_page`` above) through
        both `dry_run=False` and `dry_run=True` and asserts the two AGREE on
        both dispositions and the number of distinct `entity_path` values,
        rather than hardcoding either side's expectation (the strongest
        form of this regression test)."""
        env = self._envelope()
        cfg = _fields_config(
            domains={"shape": "list", "writers": ["employer-feed"]},
            industry={"shape": "scalar", "writers": ["employer-feed"]},
        )
        lines = [
            json.dumps(env),
            json.dumps(
                {
                    "record": "correction",
                    "target": {"type": "company", "handle": {"domains": "acme.example"}},
                    "op": "add",
                    "field": "domains",
                    "value": "acme.example",
                    "source": "script:employer-feed",
                    "observed_at": "2026-08-06T00:00:00Z",
                }
            ),
            json.dumps(
                {
                    "record": "correction",
                    "target": {"type": "company", "handle": {"domains": "acme.example"}},
                    "op": "set",
                    "field": "industry",
                    "value": "Software",
                    "source": "script:employer-feed",
                    "observed_at": "2026-08-06T00:00:00Z",
                }
            ),
        ]
        batch_text = "\n".join(lines) + "\n"

        def _run(dry_run: bool, root: Path) -> tuple[list[str], list[Path | None]]:
            wiki = root / "wiki"
            wiki.mkdir(parents=True)
            batch_path = root / "raw" / "employer-feed" / "b.jsonl"
            batch_path.parent.mkdir(parents=True)
            batch_path.write_text(batch_text)
            outcome = process_batch_file(
                batch_path,
                env,
                "employer-feed",
                index=wiki_index(wiki, reader=reader_over(root)),
                store=_store(root),
                config=cfg,
                dry_run=dry_run,
                registry_entities={},
            )
            return (
                [r.disposition for r in outcome.results],
                [r.entity_path for r in outcome.results],
            )

        real_dispositions, real_paths = _run(False, tmp_path / "real")
        dry_dispositions, dry_paths = _run(True, tmp_path / "dry")

        assert dry_dispositions == real_dispositions
        assert len(set(dry_paths)) == len(set(real_paths)) == 1

        # Hard invariant: dry run still writes NOTHING to disk.
        assert list((tmp_path / "dry" / "wiki").glob("*.md")) == []
        assert not (tmp_path / "dry" / "registry.json").exists()

        # The real run, by contrast, actually wrote the one entity.
        assert len(list((tmp_path / "real" / "wiki").glob("*.md"))) == 1


class TestCreateTypeGate971:
    """Issue athenaeum#971 AC3: the create branch's declared ``type`` gets the
    same unknown-type handling as the two other deterministic (non-LLM)
    create/upsert paths (``intake.py`` tier0_passthrough,
    ``tier0_marks.py`` tier0_handle_upsert) — reject-and-escalate
    (``disposition="raised-tier"``), never silently mint a page under an
    unrecognized or athenaeum#970-folded type.
    """

    def _envelope(self, **overrides: object) -> dict:
        return _envelope(submitter="employer-feed", **overrides)

    def test_unrecognized_type_raises_tier_and_writes_nothing(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        cfg = _fields_config(
            industry={"shape": "scalar", "writers": ["employer-feed"]},
        )
        record = {
            "record": "correction",
            "target": {
                "type": "totally-bogus-type",
                "handle": {"domains": "acme.example"},
            },
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert result.disposition == "raised-tier"
        assert "totally-bogus-type" in (result.reason or "")
        assert list(wiki.glob("*.md")) == []

    def test_folded_type_user_raises_tier_and_writes_nothing(
        self, tmp_path: Path, content_reader
    ) -> None:
        # athenaeum#970's fold enforcement teeth: `type: user` on a NEW create is no
        # longer minted verbatim — it must raise a tier, exactly like a
        # never-declared type, so the folded value cannot recur.
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        cfg = _fields_config(
            industry={"shape": "scalar", "writers": ["employer-feed"]},
        )
        record = {
            "record": "correction",
            "target": {"type": "user", "handle": {"domains": "acme.example"}},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert result.disposition == "raised-tier"
        assert list(wiki.glob("*.md")) == []

    def test_recognized_type_still_creates(self, tmp_path: Path, content_reader) -> None:
        # Control: a currently-valid type (in KNOWN_TYPES, since this test's
        # tmp wiki has no `_schema/types.md`) is unaffected by the new gate.
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        cfg = _fields_config(
            industry={"shape": "scalar", "writers": ["employer-feed"]},
        )
        record = {
            "record": "correction",
            "target": {"type": "company", "handle": {"domains": "acme.example"}},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert result.disposition == "applied"
        assert len(list(wiki.glob("*.md"))) == 1

    def test_declared_types_md_gates_over_the_known_types_fallback(
        self, tmp_path: Path, content_reader
    ) -> None:
        # When a deployment DOES have a `_schema/types.md`, that declared
        # list — not the code-side KNOWN_TYPES fallback — is authoritative.
        # A type present in KNOWN_TYPES but ABSENT from this deployment's
        # types.md must still raise a tier.
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        schema_dir = wiki / "_schema"
        schema_dir.mkdir()
        (schema_dir / "types.md").write_text(
            "| Type | Description |\n|---|---|\n| company | ... |\n"
        )
        cfg = _fields_config(
            industry={"shape": "scalar", "writers": ["employer-feed"]},
        )
        record = {
            "record": "correction",
            "target": {"type": "principle", "handle": {"domains": "acme.example"}},
            "op": "set",
            "field": "industry",
            "value": "Software",
            "source": "api:apollo",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        result = process_correction_record(
            record,
            self._envelope(),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=cfg,
        )
        assert result.disposition == "raised-tier"
        assert list(wiki.glob("*.md")) == []


class TestMixedDispositionBatch:
    def test_conformant_record_still_applies_alongside_a_fallthrough_record(
        self, tmp_path: Path, content_reader
    ) -> None:
        """§8: "A fallthrough is not a failure and never fails a batch:
        conformant records in the same batch apply normally." One malformed
        record and one conformant record in the SAME batch -- the malformed
        one raises a tier, the conformant one still writes."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        env = _envelope(submitter="enrichment-service")
        lines = [
            json.dumps(env),
            json.dumps(
                {
                    # Unparseable source -> raised-tier (§8).
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "current_title",
                    "value": "x",
                    "source": "not a valid source ref",
                    "observed_at": "2026-08-06T00:00:00Z",
                }
            ),
            json.dumps(
                {
                    # Fully conformant.
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T05:58:40Z",
                }
            ),
        ]
        batch_path = tmp_path / "raw" / "enrichment-service" / "b.jsonl"
        batch_path.parent.mkdir(parents=True)
        batch_path.write_text("\n".join(lines) + "\n")
        index = wiki_index(wiki, reader=content_reader)
        outcome = process_batch_file(
            batch_path,
            env,
            "enrichment-service",
            index=index,
            store=_store(tmp_path),
            config=_fields_config(
                current_title={"shape": "scalar", "writers": ["enrichment-service"]}
            ),
        )
        dispositions = [r.disposition for r in outcome.results]
        assert dispositions.count("raised-tier") == 1
        assert dispositions.count("applied") == 1
        assert "current_title: VP Engineering" in (wiki / "p.md").read_text()


class TestSameWriterSameDaySupersession:
    """Issue athenaeum#1803: a batch from one writer that touches field A
    (previously absent, no incumbent) then field B (existing, incumbent
    attributed to that same writer via `field_sources`) on the SAME page in
    the SAME run must not escalate field B merely because field A's apply
    already bumped the page's `updated:` stamp to today."""

    def _config(self) -> dict:
        return _fields_config(
            status={"shape": "scalar", "writers": ["enrichment-service"]},
            current_title={"shape": "scalar", "writers": ["enrichment-service"]},
        )

    def _batch_path(self, tmp_path: Path, env: dict) -> Path:
        batch_path = tmp_path / "raw" / "enrichment-service" / "b.jsonl"
        batch_path.parent.mkdir(parents=True)
        lines = [
            json.dumps(env),
            json.dumps(
                {
                    # Field A: previously absent -> applies outright (§4),
                    # bumping the page's `updated:` to today.
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "status",
                    "value": "active",
                    "source": "api:enrichment-vendor",
                    "observed_at": "2026-08-06T00:00:00Z",
                }
            ),
            json.dumps(
                {
                    # Field B: existing incumbent, equal rank, same
                    # calendar day as the (now-bumped) `updated:` stamp.
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "op": "set",
                    "field": "current_title",
                    "value": "VP Engineering",
                    "source": "api:enrichment-vendor",
                    "observed_at": f"{date.today().isoformat()}T05:58:40Z",
                }
            ),
        ]
        batch_path.write_text("\n".join(lines) + "\n")
        return batch_path

    def test_same_writer_both_apply_no_pending_questions(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "current_title": "CTO",
                "field_sources": {"current_title": "api:enrichment-vendor"},
            },
        )
        env = _envelope(submitter="enrichment-service")
        batch_path = self._batch_path(tmp_path, env)
        index = wiki_index(wiki, reader=content_reader)
        outcome = process_batch_file(
            batch_path,
            env,
            "enrichment-service",
            index=index,
            store=_store(tmp_path),
            config=self._config(),
        )
        dispositions = [r.disposition for r in outcome.results]
        assert dispositions == ["applied", "applied"]
        assert "current_title: VP Engineering" in (wiki / "p.md").read_text()
        assert not (wiki / "_pending_questions.md").exists()

    def test_different_writer_field_b_escalates(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "current_title": "CTO",
                # Same RANK (api:) but a DIFFERENT writer than the
                # incoming field-B correction.
                "field_sources": {"current_title": "api:other-vendor"},
            },
        )
        env = _envelope(submitter="enrichment-service")
        batch_path = self._batch_path(tmp_path, env)
        index = wiki_index(wiki, reader=content_reader)
        outcome = process_batch_file(
            batch_path,
            env,
            "enrichment-service",
            index=index,
            store=_store(tmp_path),
            config=self._config(),
        )
        dispositions = [r.disposition for r in outcome.results]
        assert dispositions == ["applied", "escalated"]
        # The field-A write still applied; field B's incumbent value is
        # untouched.
        assert "current_title: CTO" in (wiki / "p.md").read_text()


class TestBatchAppliedLaterThanObservedAt:
    """Issue athenaeum#3621: a multi-field batch applied a day after its
    ``observed_at`` must compare every field against the page's ``updated:``
    from BEFORE the batch first wrote it, not against the stamp its own first
    field just left."""

    @staticmethod
    def _day(offset: int) -> str:
        return (date.today() + timedelta(days=offset)).isoformat()

    def _config(self) -> dict:
        return _fields_config(
            status={"shape": "scalar", "writers": ["vendor-a", "vendor-b"]},
            current_title={"shape": "scalar", "writers": ["vendor-a", "vendor-b"]},
        )

    def _batch(
        self,
        tmp_path: Path,
        name: str,
        writer: str,
        observed: str,
        batch_id: str,
        suffix: str = "",
    ) -> tuple[Path, dict]:
        env = _envelope(submitter=writer, batch_id=batch_id)
        path = tmp_path / "raw" / writer / f"{name}.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        records = [
            {
                "record": "correction",
                "target": {"uid": "person-a"},
                "op": "set",
                "field": field,
                "value": value,
                "source": f"api:{writer}",
                "observed_at": f"{observed}T05:00:00Z",
            }
            for field, value in (
                ("status", "active" + suffix),
                ("current_title", "VP Engineering" + suffix),
            )
        ]
        path.write_text("\n".join([json.dumps(env), *map(json.dumps, records)]) + "\n")
        return path, env

    def _run(
        self, tmp_path: Path, wiki: Path, path: Path, env: dict, writer: str, content_reader
    ):
        return process_batch_file(
            path,
            env,
            writer,
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            config=self._config(),
        )

    def _page(self, wiki: Path, updated: str, writer: str) -> None:
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "status": "dormant",
                "current_title": "CTO",
                "updated": updated,
                "field_sources": {
                    "status": f"api:{writer}",
                    "current_title": f"api:{writer}",
                },
            },
        )

    def test_same_writer_next_day_batch_applies_both(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        self._page(wiki, self._day(-3), "vendor-a")
        path, env = self._batch(
            tmp_path, "b", "vendor-a", self._day(-1), "20260806T000000Z-aaaa0001"
        )
        outcome = self._run(tmp_path, wiki, path, env, "vendor-a", content_reader)
        assert [r.disposition for r in outcome.results] == ["applied", "applied"]
        text = (wiki / "p.md").read_text()
        assert "current_title: VP Engineering" in text
        assert "status: active" in text

    def test_page_touched_by_another_after_observed_at_still_defers(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        # Both fields attributed to the same writer, but the page was last
        # touched (by anything) AFTER the batch's observed_at.
        self._page(wiki, self._day(0), "vendor-a")
        path, env = self._batch(
            tmp_path, "b", "vendor-a", self._day(-1), "20260806T000000Z-aaaa0002"
        )
        outcome = self._run(tmp_path, wiki, path, env, "vendor-a", content_reader)
        assert [r.disposition for r in outcome.results] == [
            "deferred-lower-precedence",
            "deferred-lower-precedence",
        ]
        assert "current_title: CTO" in (wiki / "p.md").read_text()

    def test_field_b_defers_when_field_a_applies_outright(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "current_title": "CTO",
                "updated": self._day(0),
                "field_sources": {"current_title": "api:vendor-a"},
            },
        )
        path, env = self._batch(
            tmp_path, "b", "vendor-a", self._day(-1), "20260806T000000Z-aaaa0003"
        )
        outcome = self._run(tmp_path, wiki, path, env, "vendor-a", content_reader)
        # `status` is absent so it fills outright and stamps the page; field B
        # still loses to the pre-batch stamp that is newer than observed_at.
        assert [r.disposition for r in outcome.results] == [
            "applied",
            "deferred-lower-precedence",
        ]
        assert "current_title: CTO" in (wiki / "p.md").read_text()

    def test_second_batch_in_run_defers_against_first_batchs_stamp(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        self._page(wiki, self._day(-3), "vendor-a")
        p1, e1 = self._batch(
            tmp_path, "b1", "vendor-a", self._day(-1), "20260806T000000Z-aaaa0004"
        )
        p2, e2 = self._batch(
            tmp_path, "b2", "vendor-b", self._day(-2), "20260806T000000Z-bbbb0005", " B"
        )
        first = self._run(tmp_path, wiki, p1, e1, "vendor-a", content_reader)
        assert [r.disposition for r in first.results] == ["applied", "applied"]
        second = self._run(tmp_path, wiki, p2, e2, "vendor-b", content_reader)
        assert [r.disposition for r in second.results] == [
            "deferred-lower-precedence",
            "deferred-lower-precedence",
        ]


# ---------------------------------------------------------------------------
# §4 add/remove list ops
# ---------------------------------------------------------------------------


class TestListOps:
    def _config(self) -> dict:
        return _fields_config(backlinks={"shape": "list", "writers": ["graph-writer"]})

    def test_add_new_value_applies(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "add",
            "field": "backlinks",
            "value": "company-b",
            "source": "script:graph-writer",
            "observed_at": "2026-08-06T03:00:00Z",
        }
        result = process_correction_record(
            record,
            _envelope(submitter="graph-writer"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert "company-b" in page.read_text()

    def test_add_existing_value_is_noop(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(
            wiki,
            "p.md",
            {"uid": "person-a", "type": "person", "name": "A", "backlinks": ["company-b"]},
        )
        index = wiki_index(wiki, reader=content_reader)
        before = page.read_text()
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "add",
            "field": "backlinks",
            "value": "company-b",
            "source": "script:graph-writer",
            "observed_at": "2026-08-06T03:00:00Z",
        }
        result = process_correction_record(
            record,
            _envelope(submitter="graph-writer"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "noop"
        assert page.read_text() == before

    def test_remove_absent_value_is_noop(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(
            wiki,
            "p.md",
            {"uid": "person-a", "type": "person", "name": "A", "backlinks": ["company-c"]},
        )
        before = page.read_text()
        index = wiki_index(wiki, reader=content_reader)
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "remove",
            "field": "backlinks",
            "value": "company-b",
            "source": "script:graph-writer",
            "observed_at": "2026-08-06T03:00:00Z",
        }
        result = process_correction_record(
            record,
            _envelope(submitter="graph-writer"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "noop"
        assert page.read_text() == before

    def test_remove_present_value_applies(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(
            wiki,
            "p.md",
            {"uid": "person-a", "type": "person", "name": "A", "backlinks": ["company-b"]},
        )
        index = wiki_index(wiki, reader=content_reader)
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "remove",
            "field": "backlinks",
            "value": "company-b",
            "source": "script:graph-writer",
            "observed_at": "2026-08-06T03:00:00Z",
        }
        result = process_correction_record(
            record,
            _envelope(submitter="graph-writer"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert "company-b" not in page.read_text()


# ---------------------------------------------------------------------------
# §6.3 monotone suppression
# ---------------------------------------------------------------------------


class TestMonotone:
    def _config(self) -> dict:
        return _fields_config(
            bounced={"shape": "scalar", "writers": ["delivery-monitor"], "monotone": True}
        )

    def test_any_permitted_writer_can_set(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        page.write_text(
            page.read_text().replace(
                "name: A", "name: A\nfield_sources:\n  bounced: 'user:conv-1'"
            )
        )
        index = wiki_index(wiki, reader=content_reader)
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "bounced",
            "value": "2026-08-06",
            "source": "script:delivery-monitor",
            "observed_at": "2026-08-06T14:01:55Z",
        }
        result = process_correction_record(
            record,
            _envelope(submitter="delivery-monitor"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert result.monotone is True

    def test_unset_requires_user_tier(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        meta = {"uid": "person-a", "type": "person", "name": "A", "bounced": "2026-08-06"}
        page = _write_page(wiki, "p.md", meta)
        before = page.read_text()
        index = wiki_index(wiki, reader=content_reader)
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "bounced",
            "value": "",
            "source": "script:delivery-monitor",
            "observed_at": "2026-08-06T14:01:55Z",
        }
        result = process_correction_record(
            record,
            _envelope(submitter="delivery-monitor"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "deferred-lower-precedence"
        assert page.read_text() == before

        record["source"] = "user:conv-2026"
        result2 = process_correction_record(
            record,
            _envelope(submitter="delivery-monitor"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result2.disposition == "applied"

    def test_monotone_apply_is_logged_distinctly(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader
    ) -> None:
        """§6.3: "every monotone apply is logged distinctly so the rule is
        auditable" — not just correctly applied, but actually logged."""
        wiki = tmp_path / "wiki"
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        page.write_text(
            page.read_text().replace(
                "name: A", "name: A\nfield_sources:\n  bounced: 'user:conv-1'"
            )
        )
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "bounced",
            "value": "2026-08-06",
            "source": "script:delivery-monitor",
            "observed_at": "2026-08-06T14:01:55Z",
        }
        with caplog.at_level("INFO", logger="athenaeum.corrections"):
            result = process_correction_record(
                record,
                _envelope(submitter="delivery-monitor"),
                index=wiki_index(wiki, reader=content_reader),
                store=_store(tmp_path),
                registry_entities={},
                config=self._config(),
            )
        assert result.disposition == "applied"
        monotone_lines = [r.message for r in caplog.records if "monotone apply" in r.message]
        assert len(monotone_lines) == 1
        assert "bounced" in monotone_lines[0]


# ---------------------------------------------------------------------------
# §6.2 equal-rank tie-break on observed_at (dated branches; the undated ->
# escalate branch is covered end-to-end by TestEscalationDedup)
# ---------------------------------------------------------------------------


class TestDecideVerdictDatedTies:
    def _kwargs(self, **overrides) -> dict:
        base = dict(
            existing_source="api:apollo",
            incoming_source="api:enrichment-vendor",
            existing_value="CTO",
            incoming_value="VP Engineering",
            observed_at="2026-08-06T00:00:00Z",
            monotone=False,
            op="set",
            existing_updated="2026-08-01",
        )
        base.update(overrides)
        return base

    def test_newer_observed_at_wins(self) -> None:
        verdict, reason = decide_verdict(
            **self._kwargs(observed_at="2026-08-06", existing_updated="2026-08-01")
        )
        assert verdict == "apply"
        assert "newer" in reason

    def test_older_observed_at_defers(self) -> None:
        verdict, reason = decide_verdict(
            **self._kwargs(observed_at="2026-08-01", existing_updated="2026-08-06")
        )
        assert verdict == "defer"
        assert "newer" in reason  # "existing is newer"

    def test_indistinguishable_dates_escalate(self) -> None:
        verdict, reason = decide_verdict(
            **self._kwargs(observed_at="2026-08-06", existing_updated="2026-08-06")
        )
        assert verdict == "escalate"

    # -- issue athenaeum#1803: same-writer supersession at the
    # indistinguishable-dates branch only --

    def test_same_writer_same_day_applies(self) -> None:
        verdict, reason = decide_verdict(
            **self._kwargs(
                existing_source="api:enrichment-vendor",
                incoming_source="api:enrichment-vendor",
                observed_at="2026-08-06",
                existing_updated="2026-08-06",
                incumbent_attributed=True,
            )
        )
        assert verdict == "apply"
        assert "same writer" in reason

    def test_different_writer_same_day_still_escalates(self) -> None:
        """The existing unmodified test above already covers this with
        default (different) sources; this makes the "different writers"
        case explicit even with incumbent_attributed=True."""
        verdict, reason = decide_verdict(
            **self._kwargs(
                existing_source="api:vendor-a",
                incoming_source="api:vendor-b",
                observed_at="2026-08-06",
                existing_updated="2026-08-06",
                incumbent_attributed=True,
            )
        )
        assert verdict == "escalate"

    def test_same_writer_not_attributed_via_field_sources_still_escalates(self) -> None:
        """Same writer on both sides, but the caller signals the incumbent
        attribution came only from the page-level `source:` fallback
        (incumbent_attributed=False, the default) -- must still escalate."""
        verdict, reason = decide_verdict(
            **self._kwargs(
                existing_source="api:enrichment-vendor",
                incoming_source="api:enrichment-vendor",
                observed_at="2026-08-06",
                existing_updated="2026-08-06",
            )
        )
        assert verdict == "escalate"

    def test_unsourced_both_sides_same_day_still_escalates(self) -> None:
        """Two unsourced (rank 9) sides on the same day are never treated
        as the same writer, even with incumbent_attributed=True."""
        verdict, reason = decide_verdict(
            **self._kwargs(
                existing_source=None,
                incoming_source=None,
                observed_at="2026-08-06",
                existing_updated="2026-08-06",
                incumbent_attributed=True,
            )
        )
        assert verdict == "escalate"

    def test_same_writer_undated_branch_unchanged(self) -> None:
        """The undated branch (either date missing) is not reachable by the
        same-writer exception -- it returns exactly what it returns today
        even when incumbent_attributed=True and both sides are the same
        writer."""
        verdict, reason = decide_verdict(
            **self._kwargs(
                existing_source="api:enrichment-vendor",
                incoming_source="api:enrichment-vendor",
                observed_at=None,
                existing_updated="2026-08-06",
                incumbent_attributed=True,
            )
        )
        assert verdict == "escalate"
        assert "undated" in reason

    def test_same_writer_newer_observed_at_unchanged(self) -> None:
        """The strictly-newer branch is unaffected by the same-writer
        exception -- it already applies, for the same "newer" reason."""
        verdict, reason = decide_verdict(
            **self._kwargs(
                existing_source="api:enrichment-vendor",
                incoming_source="api:enrichment-vendor",
                observed_at="2026-08-06",
                existing_updated="2026-08-01",
                incumbent_attributed=True,
            )
        )
        assert verdict == "apply"
        assert "newer" in reason

    def test_same_writer_older_observed_at_unchanged(self) -> None:
        """The strictly-older branch is unaffected by the same-writer
        exception -- it already defers, for the same "existing is newer"
        reason."""
        verdict, reason = decide_verdict(
            **self._kwargs(
                existing_source="api:enrichment-vendor",
                incoming_source="api:enrichment-vendor",
                observed_at="2026-08-01",
                existing_updated="2026-08-06",
                incumbent_attributed=True,
            )
        )
        assert verdict == "defer"
        assert "newer" in reason


# ---------------------------------------------------------------------------
# §7.1 sensitivity routing (and §11.1 cross-product with monotone)
# ---------------------------------------------------------------------------


class TestSensitivityRouting:
    def _config(self) -> dict:
        return {
            "librarian": {
                "corrections": {
                    "fields": {
                        "bounced": {
                            "shape": "scalar",
                            "writers": ["delivery-monitor"],
                            "monotone": True,
                        }
                    },
                }
            },
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [
                    {
                        "page_type": "person",
                        "fields": ["emails", "phones", "former_emails", "alt_emails", "bounced"],
                        "to": ["excluded"],
                    }
                ],
            },
        }

    def _record(self) -> dict:
        return {
            "record": "correction",
            "target": {"type": "person", "handle": {"alt_emails": "alex@example.org"}},
            "op": "set",
            "field": "bounced",
            "value": "2026-08-06",
            "source": "api:delivery-monitor:2026-08-06",
            "observed_at": "2026-08-06T14:01:55Z",
            "note": "permanent delivery failure",
        }

    def test_routes_to_sensitive_surface_not_entity_page(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        meta = {"uid": "person-alex", "type": "person", "name": "Alex Doe"}
        page = _write_page(wiki, "p.md", meta)
        before = page.read_text()
        index = wiki_index(wiki, reader=content_reader)
        registry = {
            "person-alex": {"type": "person", "handles": {"alt_emails": ["alex@example.org"]}}
        }
        result = process_correction_record(
            self._record(),
            _envelope(submitter="delivery-monitor"),
            index=index,
            store=_store(tmp_path),
            registry_entities=registry,
            config=self._config(),
        )
        # Cross-product AC: this is simultaneously the monotone case (§6.3)
        # AND the sensitivity-routed case (§7.1) -- both must hold together.
        assert result.disposition == "routed-elsewhere"
        assert result.monotone is True
        # The entity page named by the correction is UNTOUCHED.
        assert page.read_text() == before
        # The fact actually landed on the excluded/PII surface -- as the SAME
        # markdown contact-record shape `classify_contact_value` /
        # `iter_contact_records` read and write (issue athenaeum#872), never a
        # parallel `{uid}.json` record only this router understood.
        excluded_root = tmp_path / "excluded"
        surface_file = excluded_root / "person-alex.md"
        assert surface_file.exists()
        surface_meta, _ = parse_frontmatter(surface_file.read_text())
        assert surface_meta["bounced"] == "2026-08-06"
        assert surface_meta["uid"] == "person-alex"
        # Reachable through pii's own contact-record surface scan, not just
        # at a filename this test happens to know.
        from athenaeum import pii

        assert pii.iter_contact_records(excluded_root) == [surface_file]

    def test_reapply_to_sensitive_surface_is_noop(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-alex", "type": "person", "name": "Alex Doe"})
        registry = {
            "person-alex": {"type": "person", "handles": {"alt_emails": ["alex@example.org"]}}
        }
        cfg = self._config()
        first = process_correction_record(
            self._record(),
            _envelope(submitter="delivery-monitor"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert first.disposition == "routed-elsewhere"
        second = process_correction_record(
            self._record(),
            _envelope(submitter="delivery-monitor"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert second.disposition == "noop"

    def test_reads_through_a_legacy_json_record_and_migrates_on_write(
        self, tmp_path: Path, content_reader
    ) -> None:
        """issue athenaeum#872 backward compatibility: a uid a PRE-FIX run wrote as
        ``{uid}.json`` (the shape `_write_surface_record` minted before this
        issue) is read through -- not silently orphaned -- and the very next
        write for that uid lands on the canonical ``.md`` record instead.
        """
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-alex", "type": "person", "name": "Alex Doe"})
        registry = {
            "person-alex": {"type": "person", "handles": {"alt_emails": ["alex@example.org"]}}
        }
        excluded_root = tmp_path / "excluded"
        excluded_root.mkdir(parents=True)
        legacy_file = excluded_root / "person-alex.json"
        legacy_file.write_text(
            json.dumps({"uid": "person-alex", "bounced": "2026-08-01", "note": "legacy"}),
            encoding="utf-8",
        )

        result = process_correction_record(
            self._record(),  # bounced=2026-08-06, monotone set -- applies over any prior value
            _envelope(submitter="delivery-monitor"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities=registry,
            config=self._config(),
        )
        assert result.disposition == "routed-elsewhere"

        # The legacy file is untouched -- read-through, not delete-on-read.
        assert json.loads(legacy_file.read_text())["bounced"] == "2026-08-01"

        # The write landed on the canonical markdown record, carrying the
        # legacy data forward (the `note` key survives) plus the new value.
        canonical_file = excluded_root / "person-alex.md"
        assert canonical_file.exists()
        canonical_meta, _ = parse_frontmatter(canonical_file.read_text())
        assert canonical_meta["bounced"] == "2026-08-06"
        assert canonical_meta["note"] == "legacy"


# ---------------------------------------------------------------------------
# §7.1 usage-class declaration (issue athenaeum#872): a contact-value
# correction may carry the usage class of the value it writes, routed
# through the SAME store `classify_contact_value` (issue athenaeum#866) owns --
# these tests assert AGREEMENT between the correction path and that store,
# not incidental facts like a file extension.
# ---------------------------------------------------------------------------


class TestSensitivityRoutingUsageClass:
    def _config(self) -> dict:
        return {
            "librarian": {
                "corrections": {
                    "fields": {
                        "alt_emails": {"shape": "list", "writers": ["delivery-monitor"]}
                    },
                }
            },
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [
                    {"page_type": "person", "fields": _CF, "to": ["excluded"]}
                ],
            },
        }

    def _record(self, **overrides) -> dict:
        base = {
            "record": "correction",
            "target": {"uid": "person-alex"},
            "op": "add",
            "field": "alt_emails",
            "value": "alex@example.org",
            "source": "api:delivery-monitor:2026-08-06",
            "observed_at": "2026-08-06T14:01:55Z",
        }
        base.update(overrides)
        return base

    def _setup(self, tmp_path: Path, content_reader) -> tuple[EntityIndex, dict, Path]:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-alex", "type": "person", "name": "Alex Doe"})
        return wiki_index(wiki, reader=content_reader), {}, tmp_path / "excluded"

    def test_correction_carries_a_class_agrees_with_classify_contact_value(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        index, registry, excluded_root = self._setup(tmp_path, content_reader=content_reader)
        result = process_correction_record(
            self._record(usage_class="observed"),
            _envelope(submitter="delivery-monitor"),
            index=index,
            store=_store(tmp_path),
            registry_entities=registry,
            config=self._config(),
        )
        assert result.disposition == "routed-elsewhere"

        from athenaeum import pii

        record_path = excluded_root / "person-alex.md"
        before = record_path.read_text()
        # The agreement assertion: calling `classify_contact_value` directly
        # with the SAME class/source/observed_at the correction declared
        # resolves to the SAME record and finds it already classified --
        # byte-identical, no second write. The correction path and
        # `classify_contact_value` converge on one classification, not two.
        again = pii.classify_contact_value(
            excluded_root,
            "alex@example.org",
            usage_class="observed",
            source="api:delivery-monitor:2026-08-06",
            observed_at="2026-08-06T14:01:55Z",
        )
        assert again == record_path
        assert record_path.read_text() == before
        assert (
            pii.is_outreach_eligible(pii.read_bounce_record(record_path), "alex@example.org")
            is True
        )

        # And readable through `read_entity`, filterable by usage_classes,
        # exactly as a directly-classified value is.
        read = pii.read_entity(
            open_test_store(tmp_path),
            self._config(),
            "person-alex",
            surface_class=storage.surface_class_for_page_class("person", self._config()),
            include_excluded=True,
            usage_classes=[pii.USAGE_CLASS_OBSERVED],
            reader=content_reader_for(tmp_path, self._config())
        )
        assert read is not None
        assert read.contact["alt_emails"] == ["alex@example.org"]
        assert read.classifications["alt_emails"][0].usage_class == pii.USAGE_CLASS_OBSERVED

    def test_correction_without_a_class_stays_unclassified(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        index, registry, excluded_root = self._setup(tmp_path, content_reader=content_reader)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="delivery-monitor"),
            index=index,
            store=_store(tmp_path),
            registry_entities=registry,
            config=self._config(),
        )
        assert result.disposition == "routed-elsewhere"

        from athenaeum import pii

        record_path = excluded_root / "person-alex.md"
        meta = pii.read_bounce_record(record_path)
        assert "alex@example.org" in meta.get("alt_emails", [])
        # No classification entry was written at all -- never defaulted to a
        # usable class.
        assert meta.get(pii.CONTACT_CLASSIFICATION_FIELD) is None
        classification = pii.classification_for_value(meta, "alex@example.org")
        assert classification.usage_class == pii.USAGE_CLASS_UNCLASSIFIED
        assert classification.outreach_eligible is False

        read = pii.read_entity(
            open_test_store(tmp_path),
            self._config(),
            "person-alex",
            surface_class=storage.surface_class_for_page_class("person", self._config()),
            include_excluded=True, reader=content_reader_for(tmp_path, self._config())
        )
        assert read is not None
        assert read.classifications["alt_emails"][0].usage_class == pii.USAGE_CLASS_UNCLASSIFIED

    def test_correction_cannot_downgrade(self, tmp_path: Path, content_reader) -> None:
        index, registry, excluded_root = self._setup(tmp_path, content_reader=content_reader)
        cfg = self._config()
        first = process_correction_record(
            self._record(usage_class="observed"),
            _envelope(submitter="delivery-monitor"),
            index=index,
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert first.disposition == "routed-elsewhere"

        # A second correction re-asserts the SAME (already-present) address
        # with the weaker `provider` class.
        second = process_correction_record(
            self._record(
                usage_class="provider",
                observed_at="2026-08-07T09:00:00Z",
                source="api:vendor-sync:2026-08-07",
            ),
            _envelope(submitter="delivery-monitor"),
            index=index,
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        # The field-value delta is zero (the address was already present);
        # the classification attempt is a separate, store-level question.
        assert second.disposition == "noop"

        from athenaeum import pii

        record_path = excluded_root / "person-alex.md"
        classification = pii.classification_for_value(
            pii.read_bounce_record(record_path), "alex@example.org"
        )
        # The no-downgrade rule -- enforced by
        # `pii._merge_contact_classification`, the SAME athenaeum#866 store rule,
        # not a second implementation here -- refused the provider assertion;
        # the stronger observed claim survives, provenance included.
        assert classification.usage_class == pii.USAGE_CLASS_OBSERVED
        assert classification.source == "api:delivery-monitor:2026-08-06"

    def test_invalid_usage_class_value_raises_tier(self, tmp_path: Path, content_reader) -> None:
        index, registry, _ = self._setup(tmp_path, content_reader=content_reader)
        result = process_correction_record(
            self._record(usage_class="premium"),
            _envelope(submitter="delivery-monitor"),
            index=index,
            store=_store(tmp_path),
            registry_entities=registry,
            config=self._config(),
        )
        assert result.disposition == "raised-tier"
        assert "usage_class" in result.reason

    def test_usage_class_on_non_identifier_field_raises_tier(
        self, tmp_path: Path, content_reader
    ) -> None:
        index, registry, _ = self._setup(tmp_path, content_reader=content_reader)
        cfg = self._config()
        cfg["librarian"]["corrections"]["fields"]["bounced"] = {
            "shape": "scalar",
            "writers": ["delivery-monitor"],
        }
        cfg["storage"]["routes"] = [
            {
                "page_type": "person",
                "fields": ["emails", "phones", "former_emails", "alt_emails", "bounced"],
                "to": ["excluded"],
            }
        ]
        result = process_correction_record(
            {
                "record": "correction",
                "target": {"uid": "person-alex"},
                "op": "set",
                "field": "bounced",
                "value": "2026-08-06",
                "usage_class": "observed",
                "source": "api:delivery-monitor:2026-08-06",
                "observed_at": "2026-08-06T14:01:55Z",
            },
            _envelope(submitter="delivery-monitor"),
            index=index,
            store=_store(tmp_path),
            registry_entities=registry,
            config=cfg,
        )
        assert result.disposition == "raised-tier"
        assert "usage_class" in result.reason


# ---------------------------------------------------------------------------
# §7.2 schema evolution
# ---------------------------------------------------------------------------


class TestSchemaEvolution:
    def _base_config(self, slot: dict) -> dict:
        return {
            "librarian": {
                "corrections": {
                    "fields": {
                        "custom_attr": {"shape": "scalar", "writers": ["enrichment-service"]}
                    },
                    "schema_slots": {"custom_attr": slot},
                }
            }
        }

    def _record(self) -> dict:
        return {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "custom_attr",
            "value": "some-value",
            "source": "api:enrichment-vendor",
            "observed_at": "2026-08-06T00:00:00Z",
        }

    def test_alias_of_routes_to_existing_slot(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="enrichment-service"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._base_config({"alias_of": "current_title"}),
        )
        assert result.disposition == "applied"
        assert "current_title: some-value" in page.read_text()

    def test_propose_amendment_is_held_schema_proposal(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        before = page.read_text()
        index = wiki_index(wiki, reader=content_reader)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="enrichment-service"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._base_config({"propose_amendment": True}),
        )
        assert result.disposition == "held-schema-proposal"
        assert page.read_text() == before

    def test_prose_is_recorded_as_prose(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        index = wiki_index(wiki, reader=content_reader)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="enrichment-service"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=self._base_config({"prose": True}),
        )
        assert result.disposition == "recorded-as-prose"
        assert "some-value" in page.read_text()
        # Frontmatter's own custom_attr key was NOT written -- it went to
        # body prose, not the field.
        assert "custom_attr:" not in page.read_text()


class _RacingFiles:
    """The files view of a directory, with a concurrent writer that acts just before
    each ``put`` -- after the code under test has read, before it writes."""

    def __init__(self, files: Any, before_put: Any) -> None:
        self._files = files
        self._before_put = before_put

    def put(self, name: str, data: bytes, **kwargs: Any) -> Any:
        self._before_put(name)
        return self._files.put(name, data, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._files, name)


class _RacingView:
    def __init__(self, view: Any, before_put: Any) -> None:
        self._view = view
        self.files = _RacingFiles(view.files, before_put)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._view, name)


def _race_on_put(monkeypatch: pytest.MonkeyPatch, module: Any, before_put: Any) -> None:
    real = module.dir_view
    monkeypatch.setattr(module, "dir_view", lambda root: _RacingView(real(root), before_put))


class TestStorageConflicts:
    """A write names the version it read. A page another writer changed between the
    read and the write is read again and the record decided again; one that never
    settles is handed off (``raised-tier``), never overwritten."""

    def _config(self) -> dict:
        return {
            "librarian": {
                "corrections": {
                    "fields": {
                        "current_title": {"shape": "scalar", "writers": ["enrichment-service"]},
                        "custom_attr": {"shape": "scalar", "writers": ["enrichment-service"]},
                    },
                    "schema_slots": {"custom_attr": {"prose": True}},
                }
            }
        }

    def _record(self, field: str = "current_title", value: str = "VP Engineering") -> dict:
        return {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": field,
            "value": value,
            "source": "api:enrichment-vendor",
            "observed_at": "2026-08-06T05:58:40Z",
        }

    def _apply(self, tmp_path: Path, record: dict) -> CorrectionRecordResult:
        return process_correction_record(
            record,
            _envelope(submitter="enrichment-service"),
            index=wiki_index(tmp_path / "wiki", reader=reader_over(tmp_path)),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )

    @staticmethod
    def _bump(page: Path, line: str) -> None:
        page.write_text(page.read_text().replace("name: A\n", f"name: A\n{line}\n", 1))

    def test_a_concurrent_edit_is_merged_not_overwritten(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import corrections

        page = _write_page(
            tmp_path / "wiki", "p.md", {"uid": "person-a", "type": "person", "name": "A"}
        )
        raced: list[str] = []

        def other_writer(name: str) -> None:
            if not raced:
                raced.append(name)
                self._bump(page, "nickname: Al")

        _race_on_put(monkeypatch, corrections, other_writer)
        result = self._apply(tmp_path, self._record())
        assert result.disposition == "applied"
        text = page.read_text()
        assert "current_title: VP Engineering" in text
        assert "nickname: Al" in text  # the other writer's edit survived

    def test_a_page_that_never_settles_is_handed_off_untouched(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import corrections

        page = _write_page(
            tmp_path / "wiki", "p.md", {"uid": "person-a", "type": "person", "name": "A"}
        )
        attempts: list[str] = []

        def other_writer(name: str) -> None:
            attempts.append(name)
            self._bump(page, f"edit_{len(attempts)}: x")

        _race_on_put(monkeypatch, corrections, other_writer)
        result = self._apply(tmp_path, self._record())
        assert result.disposition == "raised-tier"
        assert "kept changing" in result.reason
        assert len(attempts) == 5
        assert "current_title" not in page.read_text()

    def test_prose_write_merges_a_concurrent_edit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import corrections

        page = _write_page(
            tmp_path / "wiki", "p.md", {"uid": "person-a", "type": "person", "name": "A"}
        )
        raced: list[str] = []

        def other_writer(name: str) -> None:
            if not raced:
                raced.append(name)
                self._bump(page, "nickname: Al")

        _race_on_put(monkeypatch, corrections, other_writer)
        result = self._apply(tmp_path, self._record("custom_attr", "some-value"))
        assert result.disposition == "recorded-as-prose"
        text = page.read_text()
        assert "some-value" in text and "nickname: Al" in text

    def test_prose_write_that_never_settles_is_handed_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum import corrections

        page = _write_page(
            tmp_path / "wiki", "p.md", {"uid": "person-a", "type": "person", "name": "A"}
        )
        count: list[str] = []

        def other_writer(name: str) -> None:
            count.append(name)
            self._bump(page, f"edit_{len(count)}: x")

        _race_on_put(monkeypatch, corrections, other_writer)
        result = self._apply(tmp_path, self._record("custom_attr", "some-value"))
        assert result.disposition == "raised-tier"
        assert "some-value" not in page.read_text()

    def test_parked_store_edit_merges_a_row_parked_meanwhile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
    ) -> None:
        from athenaeum import corrections
        from athenaeum.corrections import PARKED_CORRECTIONS_FILENAME, _update_parked_corrections

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        store_path = wiki / PARKED_CORRECTIONS_FILENAME
        store_path.write_text(json.dumps({"old": {"attempts": 0}, "kept": {"attempts": 0}}))
        raced: list[str] = []

        def other_writer(name: str) -> None:
            if not raced:
                raced.append(name)
                rows = json.loads(store_path.read_text())
                rows["parked-meanwhile"] = {"attempts": 0}
                store_path.write_text(json.dumps(rows))

        def edit(rows: dict) -> None:
            rows.pop("old", None)
            rows["kept"]["attempts"] = 1

        _race_on_put(monkeypatch, corrections, other_writer)
        _update_parked_corrections(open_test_store.for_directory(wiki).store, edit)
        assert json.loads(store_path.read_text()) == {
            "kept": {"attempts": 1},
            "parked-meanwhile": {"attempts": 0},
        }

    def test_parked_store_that_never_settles_raises(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store: Any
    ) -> None:
        from athenaeum import corrections
        from athenaeum.corrections import PARKED_CORRECTIONS_FILENAME, _update_parked_corrections
        from athenaeum.storage import ConflictError

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        store_path = wiki / PARKED_CORRECTIONS_FILENAME
        store_path.write_text(json.dumps({"row": {"attempts": 0}}))
        count: list[str] = []

        def other_writer(name: str) -> None:
            count.append(name)
            store_path.write_text(json.dumps({"row": {"attempts": 0}, f"n{len(count)}": {}}))

        _race_on_put(monkeypatch, corrections, other_writer)
        with pytest.raises(ConflictError):
            _update_parked_corrections(
                open_test_store.for_directory(wiki).store, lambda rows: rows.setdefault("added", {})
            )
        assert len(count) == 5
        assert "added" not in json.loads(store_path.read_text())


# ---------------------------------------------------------------------------
# §5.3 audit ledger denominator
# ---------------------------------------------------------------------------


class TestLedgerDenominator:
    def test_dispositions_sum_to_records_total(self, tmp_path: Path) -> None:
        outcome = BatchOutcome(
            path=tmp_path / "b.jsonl",
            source="graph-writer",
            envelope=_envelope(),
            records_total=2,
            results=[
                CorrectionRecordResult(correction_id="a", disposition="applied"),
                CorrectionRecordResult(correction_id="b", disposition="noop"),
            ],
        )
        record = build_ledger_record(outcome)
        assert record["records_total"] == 2
        assert sum(record["dispositions"].values()) == 2

    def test_mismatch_raises_loudly(self, tmp_path: Path) -> None:
        outcome = BatchOutcome(
            path=tmp_path / "b.jsonl",
            source="graph-writer",
            envelope=_envelope(),
            records_total=5,  # claims 5, only 1 result -- simulated truncation
            results=[CorrectionRecordResult(correction_id="a", disposition="applied")],
        )
        with pytest.raises(AssertionError):
            build_ledger_record(outcome)

    def test_final_line_without_trailing_newline(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        raw = tmp_path / "raw" / "graph-writer"
        raw.mkdir(parents=True)
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        lines = [
            json.dumps(
                _envelope(
                    submitter="graph-writer",
                    defaults={"op": "add", "field": "backlinks", "source": "script:graph-writer"},
                )
            ),
            json.dumps(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "value": "company-b",
                    "observed_at": "2026-08-06T03:00:00Z",
                }
            ),
        ]
        # No trailing newline on the final line.
        batch.write_text("\n".join(lines))
        index = wiki_index(wiki, reader=content_reader)
        outcome = process_batch_file(
            batch,
            _envelope(
                submitter="graph-writer",
                defaults={"op": "add", "field": "backlinks", "source": "script:graph-writer"},
            ),
            "graph-writer",
            index=index,
            store=_store(tmp_path),
            config=_fields_config(backlinks={"shape": "list", "writers": ["graph-writer"]}),
        )
        assert outcome.records_total == 1
        record = build_ledger_record(outcome)  # must not raise
        assert record["records_total"] == 1


# ---------------------------------------------------------------------------
# §8/§8.1 fallthrough + handoff
# ---------------------------------------------------------------------------


class TestFallthroughHandoff:
    def test_malformed_records_reach_ordinary_intake_via_handoff(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        wiki = tmp_path / "wiki"
        raw = tmp_path / "raw" / "graph-writer"
        raw.mkdir(parents=True)
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        batch_path = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        env = _envelope(submitter="graph-writer")
        lines = [
            json.dumps(env),
            "not json at all",
            json.dumps(
                {
                    "record": "correction",
                    "target": {"uid": "no-such-entity"},
                    "op": "set",
                    "field": "current_title",
                    "value": "x",
                    "source": "api:apollo",
                    "observed_at": "2026-08-06T00:00:00Z",
                }
            ),
        ]
        batch_path.write_text("\n".join(lines) + "\n")
        index = wiki_index(wiki, reader=content_reader)
        outcome = process_batch_file(
            batch_path,
            env,
            "graph-writer",
            index=index,
            store=_store(tmp_path),
            config=_fields_config(current_title={"shape": "scalar", "writers": ["graph-writer"]}),
        )
        raised = [r for r in outcome.results if r.disposition == "raised-tier"]
        assert len(raised) == 2
        handoff_path = write_correction_handoff(
            outcome,
            raised,
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            knowledge_store=open_test_store(tmp_path),
        )
        assert handoff_path.exists()
        text = handoff_path.read_text()
        assert env["batch_id"] in text
        assert "not json at all" in text or "reason" in text


# ---------------------------------------------------------------------------
# §5.4 batch retirement
# ---------------------------------------------------------------------------


class TestRetirement:
    def test_retire_without_git_refuses(self, tmp_path: Path) -> None:
        """issue athenaeum#978 (S3, Tier B): the old silent-``unlink``
        fallback for a non-git *knowledge_root* is REMOVED (design note
        §4.4 R1) — retirement now refuses, leaving the batch in place,
        rather than silently discarding it unrecoverably."""
        batch = tmp_path / "batch.jsonl"
        batch.write_text("x\n")
        assert retire_batch(_store(tmp_path), batch) is False
        assert batch.exists()

    def test_retire_refuses_against_fake_declaring_no_recovery_capability(
        self, tmp_path: Path
    ) -> None:
        """issue athenaeum#978 (S3, Tier B AC5): even with a REAL git repo
        present, an injected store fake declaring neither ``versioned`` nor
        ``purgeable`` (design note §4.4 R1) makes retirement refuse — proving
        the gate is driven by the declared capability, not by probing
        ``knowledge_root / ".git"`` directly."""
        from tests.store_fakes import NoRecoveryStore

        _git_init(tmp_path)
        batch = tmp_path / "batch.jsonl"
        batch.write_text("x\n")
        _git(tmp_path, "add", "-A")
        _git(tmp_path, "commit", "-m", "seed")

        assert retire_batch(_store(tmp_path), batch, store=NoRecoveryStore()) is False
        assert batch.exists()

    def test_retire_with_git_removes_and_commits(self, tmp_path: Path) -> None:
        import subprocess

        subprocess.run(["git", "init", "-q", "-b", "develop", str(tmp_path)], check=True)
        subprocess.run(
            ["git", "-C", str(tmp_path), "config", "user.email", "test@example.com"],
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(tmp_path), "config", "user.name", "Test"], check=True
        )
        batch = tmp_path / "raw" / "graph-writer" / "b.jsonl"
        batch.parent.mkdir(parents=True)
        batch.write_text("x\n")
        subprocess.run(
            ["git", "-C", str(tmp_path), "add", "-A"], check=True
        )
        subprocess.run(
            ["git", "-C", str(tmp_path), "commit", "-q", "-m", "seed"],
            check=True,
            env=child_environ({"ALLOW_PROTECTED_BRANCH_COMMIT": "1", "PATH": "/usr/bin:/bin"}),
        )
        assert retire_batch(_store(tmp_path), batch) is True
        assert not batch.exists()
        log = subprocess.run(
            ["git", "-C", str(tmp_path), "log", "--oneline"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert "retired" in log


class TestRetireHeldBatch:
    """A batch the raw hold keeps out of history is adopted (screened) before it is
    retired. One that screening cannot clear is copied to the undo area and removed
    (athenaeum#3618): the hold is never bypassed and nothing about it is committed."""

    _FIELD_ROUTE = {
        "storage": {
            "routes": [
                {"page_type": "person", "fields": ["emails", "bounced"], "to": ["excluded"]}
            ]
        }
    }
    # A whole page type is routed (mapping to a location outside the index), so a
    # frontmatter-less batch cannot be screened without being processed.
    _WHOLE_TYPE = {
        "storage": {
            "mapping": {"pii": "excluded"},
            "routes": [
                {"page_type": "person", "fields": ["emails", "bounced"], "to": ["excluded"]}
            ],
        }
    }

    def _batch(self, tmp: Path, config: dict) -> Path:
        from athenaeum import raw_screening

        root = tmp / "knowledge"
        root.mkdir()
        _git_init(root)
        batch = root / "raw" / "delivery-monitor" / "20260806T140211Z-9f3ac1d2.jsonl"
        batch.parent.mkdir(parents=True)
        batch.write_text(json.dumps({"record": "correction"}) + "\n")
        raw_screening.install_raw_hold(config, unopened_store(root))
        # The hold is registered for this root, and the batch is unscreened: the hold
        # (not the absence of one) is what keeps it out of history.
        assert storage.hold_active(config) and has_raw_hold(root)
        assert facade_for(root, config).raw.unadopted() == [f"delivery-monitor/{batch.name}"]
        return batch

    @staticmethod
    def _history(root: Path) -> str:
        return subprocess.run(
            ["git", "log", "--oneline"], cwd=str(root), capture_output=True, text=True
        ).stdout

    def test_screenable_held_batch_is_adopted_snapshotted_and_removed(
        self, tmp_path: Path
    ) -> None:
        batch = self._batch(tmp_path, self._FIELD_ROUTE)
        root = batch.parents[2]
        assert (
            _retire_batch(_store(root, self._FIELD_ROUTE), batch, config=self._FIELD_ROUTE)
        ) is True
        assert not batch.exists()
        log = self._history(root)
        assert "provenance snapshot" in log and "retired" in log

    @staticmethod
    def _undo_entries() -> list[Path]:
        import os

        return sorted((Path(os.environ["ATHENAEUM_CACHE_DIR"]) / "undo").glob("*.undo"))

    def _assert_undone_never_committed(self, root: Path, batch_bytes: bytes) -> None:
        """The batch is gone, its undo copy holds its bytes, and no commit names it."""
        entries = self._undo_entries()
        copies = [e for e in entries if e.read_bytes().endswith(batch_bytes)]
        assert len(copies) == 1
        # A real store also files an undo copy of every page the correction replaced;
        # a detached store filed none. Those are the only other entries.
        for other in (e for e in entries if e not in copies):
            assert b"/wiki/" in other.read_bytes().split(b"\n", 1)[0]
        history = self._history(root)
        assert "retired" not in history and "provenance" not in history

    def test_batch_that_needs_processing_is_removed_with_an_undo_copy_never_committed(
        self, tmp_path: Path
    ) -> None:
        # athenaeum#3618: the hold is not a refusal. The held batch is copied to the undo
        # area and removed; it is never committed.
        batch = self._batch(tmp_path, self._WHOLE_TYPE)
        root = batch.parents[2]
        before = batch.read_bytes()
        assert _retire_batch(_store(root, self._WHOLE_TYPE), batch, config=self._WHOLE_TYPE) is True
        assert not batch.exists()
        self._assert_undone_never_committed(root, before)

    def test_batch_that_fails_screening_is_removed_with_an_undo_copy_never_committed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from athenaeum.storage.facade import RawSpace
        from athenaeum.storage.screen import AdoptionReport

        batch = self._batch(tmp_path, self._FIELD_ROUTE)
        root = batch.parents[2]
        before = batch.read_bytes()
        monkeypatch.setattr(
            RawSpace, "adopt", lambda self, name=None: AdoptionReport(failed=[name])
        )
        assert (
            _retire_batch(_store(root, self._FIELD_ROUTE), batch, config=self._FIELD_ROUTE)
        ) is True
        assert not batch.exists()
        self._assert_undone_never_committed(root, before)

    def test_hold_comes_from_the_run_config_not_the_on_disk_one(self, tmp_path: Path) -> None:
        """The run's config activates the hold; athenaeum.yaml on disk has no rule. An
        injected store must still not let the batch into history."""
        from athenaeum.storage import open_store

        batch = self._batch(tmp_path, self._WHOLE_TYPE)
        root = batch.parents[2]
        before = batch.read_bytes()
        (root / "athenaeum.yaml").write_text("librarian: {}\n")
        injected = open_store({}, root)
        assert (
            _retire_batch(
                _store(root, self._WHOLE_TYPE), batch, store=injected, config=self._WHOLE_TYPE
            )
        ) is True
        assert not batch.exists()
        self._assert_undone_never_committed(root, before)

    def test_public_retire_batch_reads_the_on_disk_config_not_the_run_config(
        self, tmp_path: Path
    ) -> None:
        """Negative control: the frozen public ``retire_batch`` has no config, so with
        no hold in the on-disk config it screens and snapshot-commits the batch the run
        config holds (a held one is removed without a commit). That is why
        ``run_correction_phase`` must call ``_retire_batch`` with the run's config."""
        (tmp_path / "held").mkdir()
        (tmp_path / "open").mkdir()
        held = self._batch(tmp_path / "held", self._WHOLE_TYPE)
        assert (
            _retire_batch(_store(held.parents[2], self._WHOLE_TYPE), held, config=self._WHOLE_TYPE)
        ) is True
        assert "retired" not in self._history(held.parents[2])

        batch = self._batch(tmp_path / "open", self._WHOLE_TYPE)
        root = batch.parents[2]
        (root / "athenaeum.yaml").write_text("librarian: {}\n")
        assert retire_batch(_store(root), batch) is True
        assert not batch.exists()
        assert "retired" in self._history(root)

    def test_run_correction_phase_removes_an_unscreenable_held_batch_with_an_undo_copy(
        self, tmp_path: Path, open_test_store: Any
    ) -> None:
        """With the raw hold on in the run's config, a batch that cannot be screened
        without being processed is applied, then copied to the undo area and removed:
        no snapshot or removal commit reaches history."""
        root = tmp_path / "knowledge"
        root.mkdir()
        _git_init(root)
        wiki = root / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        config = {
            **self._WHOLE_TYPE,
            "librarian": {
                "hold_unscreened_raw": True,
                "corrections": {
                    "fields": {
                        "current_title": {"shape": "scalar", "writers": ["enrichment-service"]}
                    }
                },
            },
        }
        raw = root / "raw" / "enrichment-service"
        raw.mkdir(parents=True)
        batch = raw / "20260806T140211Z-9f3ac1d2.jsonl"
        batch.write_text(
            _corrections_batch(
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
                batch_id="20260806T140211Z-9f3ac1d2",
            )
        )
        before = batch.read_bytes()
        from athenaeum import raw_screening

        raw_screening.install_raw_hold(config, unopened_store(root))
        assert has_raw_hold(root)
        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(root / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(root),
            index=wiki_index(wiki, reader=reader_over(root)),
            config=config,
            escalate_one=lambda result, outcome: False,
        )
        assert summary["dispositions"] == {"applied": 1}
        assert not batch.exists()
        self._assert_undone_never_committed(root, before)


# ---------------------------------------------------------------------------
# §3.1/§10.2 batch discovery + FIFO ordering
# ---------------------------------------------------------------------------


class TestFindCorrectionBatches:
    def test_finds_valid_batches_fifo(self, tmp_path: Path, open_test_store: Any) -> None:
        raw = tmp_path / "raw"
        (raw / "a").mkdir(parents=True)
        (raw / "b").mkdir(parents=True)
        env1 = _envelope(batch_id="1", submitter="a")
        env2 = _envelope(batch_id="2", submitter="b")
        (raw / "a" / "20260806T030000Z-11111111.jsonl").write_text(json.dumps(env1) + "\n")
        (raw / "b" / "20260806T020000Z-22222222.jsonl").write_text(json.dumps(env2) + "\n")
        found = find_correction_batches(open_test_store(tmp_path))
        assert len(found) == 2
        # FIFO by filename -- the earlier timestamp comes first.
        assert found[0][0].name == "20260806T020000Z-22222222.jsonl"

    def test_malformed_batch_not_returned(self, tmp_path: Path, open_test_store: Any) -> None:
        raw = tmp_path / "raw"
        (raw / "a").mkdir(parents=True)
        (raw / "a" / "20260806T030000Z-11111111.jsonl").write_text("not json\n")
        found = find_correction_batches(open_test_store(tmp_path))
        assert found == []


def test_load_registry_missing_returns_empty(tmp_path: Path) -> None:
    assert load_registry(_store(tmp_path)) == {}


def test_load_registry_reads_entities(tmp_path: Path) -> None:
    (tmp_path / "registry.json").write_text(
        json.dumps({"entities": {"person-a": {"type": "person"}}})
    )
    reg = load_registry(_store(tmp_path))
    assert "person-a" in reg


# ---------------------------------------------------------------------------
# §10.2 volume bounds -- an over-bound batch is deferred WHOLE, never
# refused (AC14). `run_correction_phase` is the §10.1 orchestrator these
# bounds gate.
# ---------------------------------------------------------------------------


def _corrections_batch(*records: dict, submitter: str, **envelope_overrides) -> str:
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


class TestVolumeBounds:
    def _noop_escalate(self, result: object, outcome: object) -> bool:
        return True

    def test_over_max_records_per_batch_deferred_whole(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        raw = tmp_path / "raw" / "graph-writer"
        raw.mkdir(parents=True)
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _corrections_batch(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "value": "company-b",
                },
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "value": "company-c",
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
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"backlinks": {"shape": "list", "writers": ["graph-writer"]}},
                    "max_records_per_batch": 1,  # batch carries 2 -> over bound
                }
            }
        }
        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=self._noop_escalate,
        )
        assert summary["batches_processed"] == 0
        assert summary["batches_carried_over"] == 1
        assert batch.exists()  # untouched, not deferred/mangled
        assert not (wiki / "_corrections_applied.jsonl").exists()

    def test_over_max_batch_bytes_deferred_whole(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        raw = tmp_path / "raw" / "graph-writer"
        raw.mkdir(parents=True)
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _corrections_batch(
                {
                    "record": "correction",
                    "target": {"uid": "person-a"},
                    "value": "company-b",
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
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"backlinks": {"shape": "list", "writers": ["graph-writer"]}},
                    "max_batch_bytes": 4,  # the file is obviously bigger
                }
            }
        }
        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=self._noop_escalate,
        )
        assert summary["batches_processed"] == 0
        assert summary["batches_carried_over"] == 1
        assert batch.exists()

    def test_over_max_records_per_run_carries_second_batch(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        # issue athenaeum#978 (S3): retirement now refuses against a store
        # that is not versioned rather than falling back to a silent
        # unlink, so this needs a real git repo to observe batch1 retired.
        _git_init(tmp_path)
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        _write_page(wiki, "q.md", {"uid": "person-b", "type": "person", "name": "B"})
        raw = tmp_path / "raw" / "graph-writer"
        raw.mkdir(parents=True)
        # Two separate, individually-conformant batches sorted FIFO by
        # filename (§10.2).
        batch1 = raw / "20260806T030000Z-11111111.jsonl"
        batch1.write_text(
            _corrections_batch(
                {"record": "correction", "target": {"uid": "person-a"}, "value": "company-b"},
                submitter="graph-writer",
                batch_id="20260806T030000Z-11111111",
                defaults={
                    "op": "add",
                    "field": "backlinks",
                    "source": "script:graph-writer",
                    "observed_at": "2026-08-06T03:00:00Z",
                },
            )
        )
        batch2 = raw / "20260806T040000Z-22222222.jsonl"
        batch2.write_text(
            _corrections_batch(
                {"record": "correction", "target": {"uid": "person-b"}, "value": "company-c"},
                submitter="graph-writer",
                batch_id="20260806T040000Z-22222222",
                defaults={
                    "op": "add",
                    "field": "backlinks",
                    "source": "script:graph-writer",
                    "observed_at": "2026-08-06T04:00:00Z",
                },
            )
        )
        config = {
            "librarian": {
                "corrections": {
                    "fields": {"backlinks": {"shape": "list", "writers": ["graph-writer"]}},
                    "max_records_per_run": 1,  # batch1 alone exhausts the run budget
                }
            }
        }
        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=self._noop_escalate,
        )
        assert summary["batches_processed"] == 1
        assert summary["batches_carried_over"] == 1
        assert not batch1.exists()  # applied and retired
        assert batch2.exists()  # carried over whole, untouched

        page_a = (wiki / "p.md").read_text()
        page_b = (wiki / "q.md").read_text()
        assert "company-b" in page_a
        assert "company-c" not in page_b


# ---------------------------------------------------------------------------
# athenaeum#1884: `process_correction_record` dropped `knowledge_root`/`config`
# on its `resolve_target_for_apply` call, so an `email`-keyed target always
# saw `knowledge_root=None` inside `_resolve_email_handle` and read as
# unresolvable -- the athenaeum#884 `email -> contact record -> uid -> page` join
# was dead code on the apply path. These tests pin the fixed shape end to
# end through the real production entry points, and pin AC2's specific
# `email-handle-*` reason surfacing.
# ---------------------------------------------------------------------------


def _write_contact_record(
    store: Any, config: dict, filename: str, *, uid: str, emails: list[str]
) -> Path:
    root = pii.contacts_surface_root(store, config)
    root.mkdir(parents=True, exist_ok=True)
    listed = "".join(f"  - {address}\n" for address in emails)
    path = root / filename
    path.write_text(
        f"---\nuid: {uid}\npii: true\nemails:\n{listed}---\n\nArchival data.\n",
        encoding="utf-8",
    )
    return path


class TestEmailKeyedApply:
    """AC1's shape: submit an email-keyed correction against a fixture
    contact record + entity page, through `run_correction_phase`'s real
    batch pipeline (not a hand-rolled `resolve_target`/`_resolve_email_handle`
    call), and land `applied` with no §8.1 handoff note."""

    def _config(self) -> dict:
        return {
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [
                    {"page_type": "person", "fields": _CF, "to": ["excluded"]}
                ],
            },
            "librarian": {
                "hold_unscreened_raw": False,  # these tests are about retirement, not the raw hold
                "corrections": {
                    "fields": {
                        "gmail_last_message_date": {
                            "shape": "scalar",
                            "writers": ["voltaire"],
                        }
                    }
                }
            },
        }

    def test_email_keyed_correction_applies_with_no_handoff(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        _git_init(tmp_path)
        wiki = tmp_path / "wiki"
        page = _write_page(
            wiki, "corr-1.md", {"uid": "corr-1", "type": "person", "name": "Correspondent"}
        )
        config = self._config()
        _write_contact_record(
            open_test_store(tmp_path),
            config,
            "corr-1-contact.md",
            uid="corr-1",
            emails=["correspondent@example.org"],
        )

        raw = tmp_path / "raw" / "voltaire"
        raw.mkdir(parents=True)
        batch = raw / "20260924T024000Z-db5e853b.jsonl"
        batch.write_text(
            _corrections_batch(
                {
                    "record": "correction",
                    "target": {
                        "type": "person",
                        "handle": {"email": "correspondent@example.org"},
                    },
                    "op": "set",
                    "field": "gmail_last_message_date",
                    "value": "2026-09-24T12:00:00Z",
                    "source": "email:msg-1",
                    "observed_at": "2026-09-24T12:00:00Z",
                },
                submitter="voltaire",
                batch_id="20260924T024000Z-db5e853b",
            )
        )

        def _fail_escalate(result: object, outcome: object) -> bool:
            raise AssertionError("no record in this batch should escalate/raise a tier")

        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=_fail_escalate,
        )

        assert summary["dispositions"] == {"applied": 1}
        written = page.read_text()
        assert "gmail_last_message_date" in written
        assert "2026-09-24T12:00:00Z" in written
        # No §8.1 handoff note for this batch -- nothing was raised.
        assert list(raw.glob("*.md")) == []
        assert not batch.exists()  # applied + terminal -> retired


class TestEmailHandleRaisedReasonInHandoff:
    """AC2: a raised email-handle correction's handoff note names the
    specific `email-handle-*` reason, and an ordinary (non-email-handle)
    unresolvable target keeps the pre-existing generic wording verbatim."""

    def _config(self) -> dict:
        return {
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [
                    {"page_type": "person", "fields": _CF, "to": ["excluded"]}
                ],
            },
            "librarian": {
                "corrections": {
                    "fields": {
                        "gmail_last_message_date": {
                            "shape": "scalar",
                            "writers": ["voltaire"],
                        }
                    }
                }
            },
        }

    def test_orphan_uid_reason_is_specific_not_generic(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        index = wiki_index(wiki, reader=content_reader)
        config = self._config()
        # A contact record carrying a uid with NO corresponding entity page
        # -- `_resolve_email_handle`'s orphan-uid branch, a store-consistency
        # problem its own comment says must be named, not folded into the
        # generic zero-match wording.
        _write_contact_record(
            open_test_store(tmp_path),
            config,
            "orphan-contact.md",
            uid="ghost-uid",
            emails=["orphan@example.org"],
        )

        record = {
            "record": "correction",
            "target": {"type": "person", "handle": {"email": "orphan@example.org"}},
            "op": "set",
            "field": "gmail_last_message_date",
            "value": "2026-09-24T12:00:00Z",
            "source": "email:msg-2",
            "observed_at": "2026-09-24T12:00:00Z",
        }
        result = process_correction_record(
            record,
            _envelope(submitter="voltaire"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )

        assert result.disposition == "raised-tier"
        assert "email-handle-orphan-uid" in result.reason
        assert result.reason != "target resolves to zero or several entities"

    def test_ordinary_zero_match_keeps_the_generic_reason(
        self, tmp_path: Path, content_reader
    ) -> None:
        """A non-email-handle unresolvable target must not regress: its
        `TargetResolution.reason` is `None`, so the generic wording that
        predates athenaeum#1884 still fires verbatim."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        config = _fields_config(current_title={"shape": "scalar", "writers": ["voltaire"]})
        result = process_correction_record(
            {
                "record": "correction",
                "target": {"uid": "does-not-exist"},
                "op": "set",
                "field": "current_title",
                "value": "VP Engineering",
                "source": "api:enrichment-vendor",
                "observed_at": "2026-08-06T05:58:40Z",
            },
            _envelope(submitter="voltaire"),
            index=index,
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )

        assert result.disposition == "raised-tier"
        assert result.reason == "target resolves to zero or several entities"


# ---------------------------------------------------------------------------
# athenaeum#1988: a zero-match `handle: {email}` correction is parked for
# `corrections.retry_days` instead of handed off the moment it is first
# seen -- the common case for a mechanical writer observing a correspondent
# before any person page exists for them.
# ---------------------------------------------------------------------------


class TestParkedEmailNoMatchCorrections:
    def _config(self) -> dict:
        return {
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [
                    {"page_type": "person", "fields": _CF, "to": ["excluded"]}
                ],
            },
            "librarian": {
                "hold_unscreened_raw": False,  # these tests are about retirement, not the raw hold
                "corrections": {
                    "fields": {
                        "gmail_last_message_date": {
                            "shape": "scalar",
                            "writers": ["voltaire"],
                        }
                    }
                }
            },
        }

    def _record(self, *, address: str, source: str, observed_at: str) -> dict:
        return {
            "record": "correction",
            "target": {"type": "person", "handle": {"email": address}},
            "op": "set",
            "field": "gmail_last_message_date",
            "value": observed_at,
            "source": source,
            "observed_at": observed_at,
        }

    def test_no_match_correction_is_parked_not_handed_off(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        _git_init(tmp_path)
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        raw = tmp_path / "raw" / "voltaire"
        raw.mkdir(parents=True)
        config = self._config()
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _corrections_batch(
                self._record(
                    address="stranger@example.net",
                    source="email:msg-1",
                    observed_at="2026-08-06T03:00:00Z",
                ),
                submitter="voltaire",
            )
        )

        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 8, 6),
        )

        assert summary["dispositions"] == {"parked": 1}
        # No §8.1 handoff note for a fresh park -- that is the whole point.
        assert list(raw.glob("*.md")) == []
        # The batch is terminal once the parked store owns the record.
        assert not batch.exists()

        store = load_parked_corrections(open_test_store.for_directory(wiki).store)
        assert len(store) == 1
        row = next(iter(store.values()))
        assert row["source"] == "email:msg-1"
        assert row["observed_at"] == "2026-08-06T03:00:00Z"
        assert row["first_seen"] == "2026-08-06"
        assert row["attempts"] == 0
        assert row["submitter"] == "voltaire"
        # AC6: nothing from the contacts surface -- just the handle already
        # present in the raw batch.
        assert "uid" not in row
        assert "path" not in row

    def test_parked_resolves_on_later_run_once_handle_exists(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        _git_init(tmp_path)
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        raw = tmp_path / "raw" / "voltaire"
        raw.mkdir(parents=True)
        config = self._config()
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _corrections_batch(
                self._record(
                    address="later@example.net",
                    source="email:msg-7",
                    observed_at="2026-08-06T03:00:00Z",
                ),
                submitter="voltaire",
            )
        )
        run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 8, 6),
        )
        assert len(load_parked_corrections(open_test_store.for_directory(wiki).store)) == 1

        # The sibling writer creates BOTH a person page and a contact
        # record for this correspondent between runs -- with only the
        # contact record the resolution would hit `orphan-uid`, not a
        # clean match, and the point of this test is the clean-match path.
        page = _write_page(
            wiki, "corr-7.md", {"uid": "corr-7", "type": "person", "name": "Correspondent"}
        )
        _write_contact_record(
            open_test_store(tmp_path),
            config,
            "corr-7-contact.md",
            uid="corr-7",
            emails=["later@example.net"],
        )

        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 8, 10),
        )

        assert summary["dispositions"].get("applied") == 1
        written = page.read_text()
        # Original provenance preserved -- the applied value/source/
        # observed_at are exactly what the parked row carried, not
        # something re-derived on the retry pass.
        assert "2026-08-06T03:00:00Z" in written
        assert "email:msg-7" in written
        assert load_parked_corrections(open_test_store.for_directory(wiki).store) == {}

    def test_parked_expires_after_retry_days_and_hands_off(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        _git_init(tmp_path)
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        raw = tmp_path / "raw" / "voltaire"
        raw.mkdir(parents=True)
        config = self._config()
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _corrections_batch(
                self._record(
                    address="ghost@example.net",
                    source="email:msg-9",
                    observed_at="2026-08-06T03:00:00Z",
                ),
                submitter="voltaire",
            )
        )
        run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 8, 6),
        )
        assert len(load_parked_corrections(open_test_store.for_directory(wiki).store)) == 1

        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 9, 6),  # 31 days later -- past the 30-day default
        )

        assert summary["dispositions"].get("raised-tier") == 1
        assert load_parked_corrections(open_test_store.for_directory(wiki).store) == {}
        handoffs = list(raw.glob("*.md"))
        assert len(handoffs) == 1
        text = handoffs[0].read_text()
        assert "email-handle-no-match" in text
        assert "attempt" in text
        assert "email:msg-9" in text  # original source preserved, unredacted

    def test_resubmitting_while_parked_does_not_duplicate(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        _git_init(tmp_path)
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        raw = tmp_path / "raw" / "voltaire"
        raw.mkdir(parents=True)
        config = self._config()
        record = self._record(
            address="repeat@example.net",
            source="email:msg-3",
            observed_at="2026-08-06T03:00:00Z",
        )

        batch1 = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch1.write_text(_corrections_batch(record, submitter="voltaire"))
        run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 8, 6),
        )
        store_after_first = load_parked_corrections(open_test_store.for_directory(wiki).store)
        assert len(store_after_first) == 1
        row_id = next(iter(store_after_first))
        first_seen = store_after_first[row_id]["first_seen"]

        # The SAME correction (identical target/op/field/value) is
        # re-submitted a day later, exactly as a mechanical writer that
        # re-observes the same unresolved correspondent every cycle would.
        batch2 = raw / "20260807T030000Z-2b3c4d5e.jsonl"
        raw.mkdir(parents=True, exist_ok=True)
        batch2.write_text(
            _corrections_batch(
                record, submitter="voltaire", batch_id="20260807T030000Z-2b3c4d5e"
            )
        )
        run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 8, 7),
        )

        store_after_second = load_parked_corrections(open_test_store.for_directory(wiki).store)
        assert len(store_after_second) == 1  # not duplicated
        assert store_after_second[row_id]["first_seen"] == first_seen  # not reset

    def test_expired_handoff_is_recorded_raised_tier_and_not_duplicated(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        """Regression for a Sentry finding on PR#1989 (athenaeum#1988): the
        expiry-handoff branch of `retry_parked_corrections` wrote the
        handoff/ledger with `result.disposition` still `"parked"`, so
        `build_ledger_record` never added the record to
        `raised_tier_refs` and `previously_handed_off_refs`
        -- which §8.1's own idempotency check keys on -- could never see
        this handoff as already having happened. Pins both the ledger shape
        AND the observable "run the phase twice, still exactly one handoff"
        behaviour."""
        _git_init(tmp_path)
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True)
        raw = tmp_path / "raw" / "voltaire"
        raw.mkdir(parents=True)
        config = self._config()
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _corrections_batch(
                self._record(
                    address="expiring@example.net",
                    source="email:msg-11",
                    observed_at="2026-08-06T03:00:00Z",
                ),
                submitter="voltaire",
            )
        )
        run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 8, 6),
        )
        store = load_parked_corrections(open_test_store.for_directory(wiki).store)
        assert len(store) == 1
        correction_id = next(iter(store))
        batch_id = store[correction_id]["batch_id"]

        # First phase run past the retry window -- expires and hands off.
        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 9, 6),
        )
        assert summary["dispositions"].get("raised-tier") == 1
        assert load_parked_corrections(open_test_store.for_directory(wiki).store) == {}
        assert len(list(raw.glob("*.md"))) == 1

        # The bug's exact signature: the handoff must be recorded under
        # `raised_tier_refs`, which is what the §8.1 idempotency
        # check reads -- not silently dropped because the ledger line still
        # said "parked".
        # The parked row keeps the record's original ordinal (0).
        assert store[correction_id]["ordinal"] == 0
        assert 0 in previously_handed_off_refs(open_test_store.for_directory(wiki).store, batch_id)

        # Second phase run (the parked row is already gone, exactly as it
        # would be after a clean run) -- must not re-emit a handoff.
        run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda result, outcome: True,
            now=date(2026, 9, 6),
        )
        assert len(list(raw.glob("*.md"))) == 1


# ---------------------------------------------------------------------------
# List value identity: YAML-parsed dates and dict key order
# ---------------------------------------------------------------------------


class TestListValueIdentityAcrossYamlAndJson:
    """A list entry read from YAML frontmatter and the same entry submitted in
    a JSON batch must compare equal. YAML parses an unquoted ``2023-10-01`` to
    a ``datetime.date``; JSON can only carry the string. Before the fix, an
    ``op: remove`` of such an entry resolved to a silent ``noop``."""

    HISTORY_PAGE = (
        "---\n"
        "uid: person-h\n"
        "type: person\n"
        "name: Dana Example\n"
        "employment_history:\n"
        "- title: Director\n"
        "  organization_name: Example Corp\n"
        "  start_date: 2023-10-01\n"
        "  current: true\n"
        "- title: Lead\n"
        "  organization_name: Sample Ltd\n"
        "  start_date: 2020-02-01\n"
        "  end_date: 2022-02-01\n"
        "  current: false\n"
        "---\n\n# Dana Example\n\nBody.\n"
    )

    def _config(self) -> dict:
        return _fields_config(
            employment_history={"shape": "list", "writers": ["enrichment-service"]}
        )

    def _run(
        self, tmp_path: Path, op: str, value: dict, content_reader
    ) -> tuple[CorrectionRecordResult, Path]:
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True, exist_ok=True)
        page = wiki / "person-h.md"
        if not page.exists():
            page.write_text(self.HISTORY_PAGE, encoding="utf-8")
        result = process_correction_record(
            {
                "record": "correction",
                "target": {"uid": "person-h"},
                "op": op,
                "field": "employment_history",
                "value": value,
                "source": "api:enrichment-vendor",
                "observed_at": "2026-10-30T04:06:00Z",
            },
            _envelope(submitter="enrichment-service"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        return result, page

    def test_remove_matches_an_entry_whose_date_yaml_parsed(
        self, tmp_path: Path, content_reader
    ) -> None:
        # The JSON form of the stored entry: the date is a string.
        value = {
            "title": "Director",
            "organization_name": "Example Corp",
            "start_date": "2023-10-01",
            "current": True,
        }
        result, page = self._run(tmp_path, "remove", value, content_reader=content_reader)

        assert result.disposition == "applied", result.reason
        meta, _ = parse_frontmatter(page.read_text(encoding="utf-8"))
        assert [h["organization_name"] for h in meta["employment_history"]] == ["Sample Ltd"]
        # The surviving entry keeps its own stored dates.
        assert str(meta["employment_history"][0]["start_date"]) == "2020-02-01"

    def test_remove_ignores_dict_key_order(self, tmp_path: Path, content_reader) -> None:
        value = {
            "current": True,
            "start_date": "2023-10-01",
            "organization_name": "Example Corp",
            "title": "Director",
        }
        result, _ = self._run(tmp_path, "remove", value, content_reader=content_reader)

        assert result.disposition == "applied", result.reason

    def test_add_of_an_already_present_entry_is_a_noop(
        self, tmp_path: Path, content_reader
    ) -> None:
        value = {
            "title": "Lead",
            "organization_name": "Sample Ltd",
            "start_date": "2020-02-01",
            "end_date": "2022-02-01",
            "current": False,
        }
        wiki = tmp_path / "wiki"
        wiki.mkdir(parents=True, exist_ok=True)
        page = wiki / "person-h.md"
        page.write_text(self.HISTORY_PAGE, encoding="utf-8")
        before = page.read_text(encoding="utf-8")

        result, _ = self._run(tmp_path, "add", value, content_reader=content_reader)

        assert result.disposition == "noop", result.reason
        assert page.read_text(encoding="utf-8") == before

    def test_a_different_date_still_does_not_match(self, tmp_path: Path, content_reader) -> None:
        value = {
            "title": "Director",
            "organization_name": "Example Corp",
            "start_date": "2023-10-02",
            "current": True,
        }
        result, _ = self._run(tmp_path, "remove", value, content_reader=content_reader)

        assert result.disposition == "noop"


# ---------------------------------------------------------------------------
# Issue athenaeum#2196 AC2: an `op: remove` on a contact-identifier field must
# not leave the removed address's `contact_classification` /
# `identifier_validity` entries behind on the surface record.
# ---------------------------------------------------------------------------


class TestRemoveDropsOrphanedContactFacts:
    def _config(self) -> dict:
        return {
            "librarian": {
                "corrections": {
                    "fields": {
                        "emails": {"shape": "list", "writers": ["delivery-monitor"]}
                    },
                }
            },
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [
                    {"page_type": "person", "fields": _CF, "to": ["excluded"]}
                ],
            },
        }

    def _write_surface(self, excluded_root: Path, lines: list[str]) -> Path:
        excluded_root.mkdir(parents=True, exist_ok=True)
        record = excluded_root / "person-alex.md"
        record.write_text("\n".join(["---", *lines, "---", "", "Synthetic.", ""]), encoding="utf-8")
        return record

    def _remove(self, tmp_path: Path, value: str, content_reader) -> CorrectionRecordResult:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-alex", "type": "person", "name": "Alex Doe"})
        record = {
            "record": "correction",
            "target": {"uid": "person-alex"},
            "op": "remove",
            "field": "emails",
            "value": value,
            "source": "api:delivery-monitor:2026-10-29",
            "observed_at": "2026-10-29T00:00:00Z",
        }
        return process_correction_record(
            record,
            _envelope(submitter="delivery-monitor"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )

    def test_removed_address_drops_its_classification_and_validity(
        self, tmp_path: Path, content_reader
    ) -> None:
        excluded_root = tmp_path / "excluded"
        self._write_surface(
            excluded_root,
            [
                "uid: person-alex",
                "pii: true",
                "emails:",
                "  - x@example.org",
                "contact_classification:",
                "  - identifier: x@example.org",
                "    usage_class: observed",
                "    source: 'script:synthetic-importer'",
                "    observed_at: '2026-10-01'",
                "identifier_validity:",
                "  - identifier: x@example.org",
                "    valid_until: '2026-01-02'",
            ],
        )

        result = self._remove(tmp_path, "x@example.org", content_reader=content_reader)

        assert result.disposition == "routed-elsewhere", result.reason
        meta = pii.read_bounce_record(excluded_root / "person-alex.md")
        assert "x@example.org" not in (meta.get("emails") or [])
        assert meta.get(pii.CONTACT_CLASSIFICATION_FIELD) is None
        assert meta.get(pii.IDENTIFIER_VALIDITY_FIELD) is None

    def test_still_listed_on_another_field_keeps_the_entries(
        self, tmp_path: Path, content_reader
    ) -> None:
        excluded_root = tmp_path / "excluded"
        self._write_surface(
            excluded_root,
            [
                "uid: person-alex",
                "pii: true",
                "emails:",
                "  - x@example.org",
                "alt_emails:",
                "  - x@example.org",
                "contact_classification:",
                "  - identifier: x@example.org",
                "    usage_class: observed",
                "    source: 'script:synthetic-importer'",
                "    observed_at: '2026-10-01'",
                "identifier_validity:",
                "  - identifier: x@example.org",
                "    valid_until: '2026-01-02'",
            ],
        )

        result = self._remove(tmp_path, "x@example.org", content_reader=content_reader)

        assert result.disposition == "routed-elsewhere", result.reason
        meta = pii.read_bounce_record(excluded_root / "person-alex.md")
        assert "x@example.org" not in (meta.get("emails") or [])
        assert "x@example.org" in (meta.get("alt_emails") or [])
        entries = pii.contact_classification_entries(meta)
        assert [e["identifier"] for e in entries] == ["x@example.org"]
        validity = pii.identifier_validity_entries(meta)
        assert [e["identifier"] for e in validity] == ["x@example.org"]


class TestAttributionSeamWiring:
    """Issue athenaeum#2210: the ``op == "add"`` branch calls the seam after
    the delta gate decides a value is genuinely new, for a contact-
    identifier field routed to an excluded surface. Observe mode is
    byte-identical except D1-narrow, which is enforced: ``noop`` with reason
    ``attribution-non-personal``, and the value is never filed."""

    def _config(self) -> dict:
        return {
            "librarian": {
                "corrections": {
                    "fields": {
                        "emails": {"shape": "list", "writers": ["delivery-monitor"]}
                    },
                }
            },
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [
                    {"page_type": "person", "fields": _CF, "to": ["excluded"]}
                ],
            },
        }

    def _add(
        self,
        tmp_path: Path,
        value: str,
        *,
        attribution_context: object = None,
        dry_run: bool = False,
    ) -> "CorrectionRecordResult":
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-alex", "type": "person", "name": "Alex Doe"})
        record = {
            "record": "correction",
            "target": {"uid": "person-alex"},
            "op": "add",
            "field": "emails",
            "value": value,
            "source": "api:delivery-monitor:2026-10-29",
            "observed_at": "2026-10-29T00:00:00Z",
        }
        return process_correction_record(
            record,
            _envelope(submitter="delivery-monitor"),
            index=wiki_index(wiki, reader=reader_over(tmp_path)),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
            attribution_context=attribution_context,
            dry_run=dry_run,
        )

    def test_observe_mode_is_byte_identical_and_logs(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        without_context = self._add(tmp_path, "quinn@example.org")
        assert without_context.disposition == "routed-elsewhere", without_context.reason
        excluded_root = tmp_path / "excluded"
        before = (excluded_root / "person-alex.md").read_text(encoding="utf-8")

        tmp_path_2 = tmp_path.parent / (tmp_path.name + "-with-context")
        context = pii_attribution.build_attribution_context(
            open_test_store(tmp_path_2), self._config()
        )
        with_context = self._add(tmp_path_2, "quinn@example.org", attribution_context=context)
        assert with_context.disposition == "routed-elsewhere", with_context.reason
        after = (tmp_path_2 / "excluded" / "person-alex.md").read_text(encoding="utf-8")
        assert before == after

        log_path = pii_attribution.default_attribution_log_path(context.contacts_root)
        rows = [
            json.loads(line)
            for line in log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert any(
            r["target_uid"] == "person-alex" and r["writer"] == "correction-add"
            for r in rows
        )

    def test_d1_narrow_is_enforced_as_noop(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        context = pii_attribution.build_attribution_context(
            open_test_store(tmp_path), self._config()
        )
        result = self._add(tmp_path, "noreply@example.org", attribution_context=context)
        assert result.disposition == "noop"
        assert result.reason == "attribution-non-personal"
        excluded_record = tmp_path / "excluded" / "person-alex.md"
        if excluded_record.exists():
            meta = pii.read_bounce_record(excluded_record)
            assert "noreply@example.org" not in (meta.get("emails") or [])

        suspects = list((context.contacts_root / "_attribution" / "suspects").glob("*.md"))
        assert len(suspects) == 1
        meta, _ = parse_frontmatter(suspects[0].read_text(encoding="utf-8"))
        assert meta["shadow"] is False
        assert meta["disposition"] == "non-personal"

    def test_dry_run_never_writes_a_log_row_or_suspect_file(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        """Seer PR review finding (athenaeum#2210): calling the seam at all
        appends a log row as its own side effect, so a dry-run correction
        must never call it — even to preview a D1-narrow enforcement."""
        context = pii_attribution.build_attribution_context(
            open_test_store(tmp_path), self._config()
        )
        result = self._add(
            tmp_path, "noreply@example.org", attribution_context=context, dry_run=True
        )
        # Dry-run falls back to ordinary (non-attribution) behavior: it
        # previews the sensitivity-routed "apply" shape, not the
        # enforcement a real run would make.
        assert result.disposition == "routed-elsewhere", result.reason
        log_path = pii_attribution.default_attribution_log_path(context.contacts_root)
        assert not log_path.exists()
        suspects_dir = context.contacts_root / "_attribution" / "suspects"
        assert not suspects_dir.exists() or list(suspects_dir.glob("*.md")) == []


class TestEnforceModeEscalatesASuspectValue:
    """Issue athenaeum#2220: under `enforce`, a non-D1-narrow suspect value
    is escalated (not applied) and parked non-shadow; under `observe` the
    same value is filed exactly as ``TestAttributionSeamWiring`` already
    pins for a suspect verdict."""

    #: Role local part (D1-role -> SUSPECT, question class
    #: ``role-unmatched``), not D1-narrow -- the case this issue adds.
    _ROLE_ADDRESS = "info@vendor.example.org"

    def _config(self, mode: str) -> dict:
        return {
            "librarian": {
                "corrections": {
                    "fields": {
                        "emails": {"shape": "list", "writers": ["delivery-monitor"]}
                    },
                },
                "attribution": {"mode": mode},
            },
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [
                    {"page_type": "person", "fields": _CF, "to": ["excluded"]}
                ],
            },
        }

    def _add(
        self, tmp_path: Path, value: str, *, config: dict, attribution_context: object
    ) -> "CorrectionRecordResult":
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-alex", "type": "person", "name": "Alex Doe"})
        record = {
            "record": "correction",
            "target": {"uid": "person-alex"},
            "op": "add",
            "field": "emails",
            "value": value,
            "source": "api:delivery-monitor:2026-10-29",
            "observed_at": "2026-10-29T00:00:00Z",
        }
        return process_correction_record(
            record,
            _envelope(submitter="delivery-monitor"),
            index=wiki_index(wiki, reader=reader_over(tmp_path)),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
            attribution_context=attribution_context,
            dry_run=False,
        )

    def test_enforce_mode_escalates_and_parks_non_shadow(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        config = self._config("enforce")
        context = pii_attribution.build_attribution_context(open_test_store(tmp_path), config)
        result = self._add(tmp_path, self._ROLE_ADDRESS, config=config, attribution_context=context)
        assert result.disposition == "escalated"
        assert result.reason == "attribution-suspect"
        excluded_record = tmp_path / "excluded" / "person-alex.md"
        if excluded_record.exists():
            meta = pii.read_bounce_record(excluded_record)
            assert self._ROLE_ADDRESS not in (meta.get("emails") or [])

        suspects = list((context.contacts_root / "_attribution" / "suspects").glob("*.md"))
        assert len(suspects) == 1
        meta, _ = parse_frontmatter(suspects[0].read_text(encoding="utf-8"))
        assert meta["shadow"] is False
        assert meta["disposition"] == "suspect"

    def test_observe_mode_still_files_the_suspect_value(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        config = self._config("observe")
        context = pii_attribution.build_attribution_context(open_test_store(tmp_path), config)
        result = self._add(tmp_path, self._ROLE_ADDRESS, config=config, attribution_context=context)
        assert result.disposition == "routed-elsewhere", result.reason
        excluded_record = tmp_path / "excluded" / "person-alex.md"
        meta = pii.read_bounce_record(excluded_record)
        assert self._ROLE_ADDRESS in (meta.get("emails") or [])

        suspects = list((context.contacts_root / "_attribution" / "suspects").glob("*.md"))
        assert len(suspects) == 1
        meta2, _ = parse_frontmatter(suspects[0].read_text(encoding="utf-8"))
        assert meta2["shadow"] is True
        assert meta2["disposition"] == "suspect"


def test_value_key_treats_dates_and_iso_strings_alike() -> None:
    from datetime import datetime

    from athenaeum.corrections import _value_key

    assert _value_key(date(2023, 10, 1)) == _value_key("2023-10-01")
    assert _value_key({"d": date(2023, 10, 1), "a": 1}) == _value_key({"a": 1, "d": "2023-10-01"})
    assert _value_key([date(2023, 10, 1)]) == _value_key(["2023-10-01"])
    assert _value_key(datetime(2023, 10, 1, 12, 0)) == _value_key("2023-10-01T12:00:00")
    assert _value_key("x") == "x"
    assert _value_key({"a": 1}) != _value_key({"a": 2})


# ---------------------------------------------------------------------------
# Trust-graph wiring (issue athenaeum#2331, TG3) -- compare_sources consulted
# by decide_verdict and the op=="remove" branch, behind
# librarian.source_trust_enabled.
# ---------------------------------------------------------------------------


class TestTrustGraphListRemovalFlip:
    """Seam 2 (tier-0 list removal): a matching edge flips the
    `op == "remove"` verdict exactly like it flips `decide_verdict`'s --
    the control proving `_trust_edge_verdict`'s result is actually
    threaded through the non-monotone branch of
    `process_correction_record`'s own `elif op == "remove"` arm, not just
    unreachable dead code."""

    def _page(self, wiki: Path) -> Path:
        return _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "verified_domains": ["example.com"],
                "field_sources": {
                    "verified_domains": [{"value": "example.com", "source": "user:conv-1"}]
                },
            },
        )

    def _record(self) -> dict:
        return {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "remove",
            "field": "verified_domains",
            "value": "example.com",
            "source": "api:govdb",
            "observed_at": "2026-08-06T00:00:00Z",
        }

    def test_flag_off_defers_like_today(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        self._page(wiki)
        cfg = _fields_config(verified_domains={"shape": "list", "writers": ["govdb-feed"]})
        config = _with_trust(cfg, enabled=False, edges=[])
        result = process_correction_record(
            self._record(),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )
        assert result.disposition == "deferred-lower-precedence"
        assert result.reason == "incoming rank 3 outranked by existing rank 1"

    def test_matching_edge_flips_to_applied(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        self._page(wiki)
        edges = [
            {
                "domain": {"entity_type": "person", "field": "verified_domains"},
                "over": "api:govdb",
                "under": "user",
            }
        ]
        cfg = _fields_config(verified_domains={"shape": "list", "writers": ["govdb-feed"]})
        config = _with_trust(cfg, enabled=True, edges=edges)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )
        assert result.disposition == "applied"
        assert "edge[0]" in result.reason


class TestTrustGraphFlagOffByteIdentical:
    """AC1: "with the flag off, or with no edges, decide_verdict output and
    the list-removal behaviour are byte-identical over the existing test
    corpus." Every pre-existing test class above already proves this (none
    of them pass trust kwargs). These two prove it end-to-end through
    `process_correction_record` in the two cases most likely to regress:
    edges configured but the flag off, and the flag on but no edge
    matching this pair's domain."""

    def _config(self) -> dict:
        return _fields_config(revenue={"shape": "scalar", "writers": ["govdb-feed"]})

    def _page(self, wiki: Path) -> Path:
        return _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "user:self-report",
            },
        )

    def _record(self) -> dict:
        return {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "revenue",
            "value": "500",
            "source": "api:govdb",
            "observed_at": "2026-08-06T00:00:00Z",
        }

    def test_flag_off_defers_exactly_like_today_even_with_a_matching_edge_configured(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        self._page(wiki)
        edges = [
            {
                "domain": {"entity_type": "person", "field": "revenue"},
                "over": "api:govdb",
                "under": "user",
                "note": "govdb beats self-report on revenue",
            }
        ]
        config = _with_trust(self._config(), enabled=False, edges=edges)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )
        assert result.disposition == "deferred-lower-precedence"
        assert result.reason == "incoming rank 3 outranked by existing rank 1"

    def test_flag_on_no_matching_edge_keeps_todays_reason_text(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        self._page(wiki)
        edges = [
            {
                # Different entity_type -- never matches this claim's domain.
                "domain": {"entity_type": "company", "field": "revenue"},
                "over": "api:govdb",
                "under": "user",
            }
        ]
        config = _with_trust(self._config(), enabled=True, edges=edges)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )
        assert result.disposition == "deferred-lower-precedence"
        assert result.reason == "incoming rank 3 outranked by existing rank 1"

    def test_flag_on_matching_edge_flips_the_verdict(self, tmp_path: Path, content_reader) -> None:
        """Not an AC1 case -- the control proving the wiring actually does
        something when the operator turns it on with a matching edge."""
        wiki = tmp_path / "wiki"
        self._page(wiki)
        edges = [
            {
                "domain": {"entity_type": "person", "field": "revenue"},
                "over": "api:govdb",
                "under": "user",
            }
        ]
        config = _with_trust(self._config(), enabled=True, edges=edges)
        result = process_correction_record(
            self._record(),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )
        assert result.disposition == "applied"
        assert "edge[0]" in result.reason

    def test_flag_on_matching_edge_can_also_defer(self, tmp_path: Path, content_reader) -> None:
        """The OUTRANKED side of the same edge: incoming is the edge's
        `under` selector, so it is now the DEMOTED side -- without the
        edge, `user:` (rank 1) would trivially outrank `api:` (rank 3) and
        apply. Exercises `_trust_edge_verdict`'s OUTRANKED branch, not just
        OUTRANKS/INCOMPARABLE."""
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "api:govdb",
            },
        )
        edges = [
            {
                "domain": {"entity_type": "person", "field": "revenue"},
                "over": "api:govdb",
                "under": "user",
            }
        ]
        config = _with_trust(self._config(), enabled=True, edges=edges)
        record = dict(self._record())
        record["source"] = "user:self-report"
        result = process_correction_record(
            record,
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )
        assert result.disposition == "deferred-lower-precedence"
        assert "edge[0]" in result.reason


class TestTrustGraphMonotoneGuardF9:
    """F9: the monotone-unset guard stays keyed on `source_rank == 1`
    alone -- edges are NEVER consulted for a monotone op, in either the
    scalar (`decide_verdict`) or list-removal branch."""

    def test_scalar_matching_edge_cannot_grant_monotone_unset(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {"uid": "person-a", "type": "person", "name": "A", "bounced": "2026-08-06"},
        )
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "bounced",
            "value": "",  # monotone unset
            "source": "script:delivery-monitor",
            "observed_at": "2026-08-06T14:01:55Z",
        }
        # If F9 were broken, this edge would make `script` outrank `user`
        # in exactly this domain and grant the unset.
        edges = [
            {
                "domain": {"entity_type": "person", "field": "bounced"},
                "over": "script",
                "under": "user",
            }
        ]
        cfg = _fields_config(
            bounced={"shape": "scalar", "writers": ["delivery-monitor"], "monotone": True}
        )
        config = _with_trust(cfg, enabled=True, edges=edges)
        result = process_correction_record(
            record,
            _envelope(submitter="delivery-monitor"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )
        assert result.disposition == "deferred-lower-precedence"
        assert result.reason == "monotone unset requires user: tier"

    def test_list_removal_matching_edge_cannot_grant_monotone_unset(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        meta = {
            "uid": "person-a",
            "type": "person",
            "name": "A",
            "verified_domains": ["example.com"],
            "field_sources": {
                "verified_domains": [{"value": "example.com", "source": "user:conv-1"}]
            },
        }
        _write_page(wiki, "p.md", meta)
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "remove",
            "field": "verified_domains",
            "value": "example.com",
            "source": "script:delivery-monitor",
            "observed_at": "2026-08-06T14:01:55Z",
        }
        edges = [
            {
                "domain": {"entity_type": "person", "field": "verified_domains"},
                "over": "script",
                "under": "user",
            }
        ]
        cfg = _fields_config(
            verified_domains={
                "shape": "list",
                "writers": ["delivery-monitor"],
                "monotone": True,
            }
        )
        config = _with_trust(cfg, enabled=True, edges=edges)
        result = process_correction_record(
            record,
            _envelope(submitter="delivery-monitor"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )
        assert result.disposition == "deferred-lower-precedence"
        assert result.reason == "monotone unset requires user: tier"


class TestTrustGraphIncomparableEscalates:
    """`incomparable` maps to `escalate`, and every verdict reason names
    the matching edge(s)."""

    def test_contradictory_edges_escalate_naming_both_edges(self) -> None:
        edges = [
            parse_edge(
                {
                    "domain": {"entity_type": "person", "field": "revenue"},
                    "over": "api:govdb",
                    "under": "user",
                }
            ),
            parse_edge(
                {
                    "domain": {"entity_type": "person", "field": "revenue"},
                    "over": "user",
                    "under": "api:govdb",
                }
            ),
        ]
        verdict, reason = decide_verdict(
            existing_source="user:self-report",
            incoming_source="api:govdb",
            existing_value="100",
            incoming_value="500",
            observed_at="2026-08-06",
            monotone=False,
            op="set",
            existing_updated="2026-08-01",
            trust_domain={
                "entity_type": "person",
                "field": "revenue",
                "evidence_kind": "unknown",
            },
            trust_edges=edges,
        )
        assert verdict == "escalate"
        assert "edge[0]" in reason and "edge[1]" in reason


def test_trust_edge_verdict_f5_guard_survives_a_malformed_existing_source() -> None:
    """`_trust_edge_verdict`'s F5 guard parses `existing_source` to decide
    whether to disable the edges (user:/witnessed: incumbent) -- it must
    never be the first thing in this module to raise on a bad source value
    it did not create, matching `precedence.source_rank`'s own defensive
    handling. A malformed source can't parse to user/witnessed, so the
    guard does not disable the edges; `compare_sources`'s own (separately
    tested) defensive handling takes it from there -- this test's job is
    only "does not raise", not re-deriving that result."""
    from athenaeum.corrections import _trust_edge_verdict

    edges = [
        parse_edge(
            {
                "domain": {"entity_type": "person", "field": "revenue"},
                "over": "api:govdb",
                "under": "user",
            }
        )
    ]
    result = _trust_edge_verdict(
        incoming_source="api:govdb",
        existing_source=" bad",  # leading whitespace -- parse_source raises ValueError
        trust_domain={"entity_type": "person", "field": "revenue", "evidence_kind": "unknown"},
        trust_edges=edges,
        incoming_is_rule_compiled=True,
    )
    assert result is None or result[0] in ("apply", "defer", "escalate")


class TestTrustGraphRuleOriginGuardF5:
    """F5: an edge never promotes a rule-compiled correction over a
    `user:`/`witnessed:` incumbent, on BOTH `rules.py` emit paths. The
    structured `rule_origin` marker (not the free-text `note`) is what the
    guard reads."""

    def _config(self, edges: list[dict]) -> dict:
        cfg = _fields_config(revenue={"shape": "scalar", "writers": ["govdb-rule"]})
        return _with_trust(cfg, enabled=True, edges=edges)

    def test_general_compile_path_never_promotes_over_user(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "user:self-report",
            },
        )
        # rules.py:924 ("source": spec.source) emits the declared source
        # verbatim.
        spec = CorrectionSpec(
            target={"uid": "person-a"}, op="set", field="revenue", value="500", source="api:govdb"
        )
        record = build_correction_record(spec, {}, rule_tag="govdb-revenue@1")
        assert record["rule_origin"] == "govdb-revenue@1"

        edges = [
            {
                "domain": {"entity_type": "person", "field": "revenue"},
                "over": "api:govdb",
                "under": "user",
            }
        ]
        result = process_correction_record(
            record,
            _envelope(submitter="govdb-rule"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(edges),
        )
        assert result.disposition == "deferred-lower-precedence", result.reason

    def test_general_compile_path_control_edge_still_fires_against_non_user_incumbent(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Control: the SAME shape of edge DOES promote a rule-compiled
        correction over a non-user/witnessed incumbent -- the guard is
        scoped to F5, not a blanket "rule-compiled never wins"."""
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "api:other-vendor",
            },
        )
        spec = CorrectionSpec(
            target={"uid": "person-a"}, op="set", field="revenue", value="500", source="api:govdb"
        )
        record = build_correction_record(spec, {}, rule_tag="govdb-revenue@1")
        edges = [
            {
                "domain": {"entity_type": "person", "field": "revenue"},
                "over": "api:govdb",
                "under": "api:other-vendor",
            }
        ]
        result = process_correction_record(
            record,
            _envelope(submitter="govdb-rule"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(edges),
        )
        assert result.disposition == "applied", result.reason

    def test_preserved_log_path_never_promotes_over_witnessed(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "witnessed:session-77",
            },
        )
        spec = CorrectionSpec(
            target={"uid": "person-a"},
            op="set",
            field="revenue",
            value="500",
            source="script:ingest-bot",
        )
        record = build_correction_record(spec, {}, rule_tag="ingest-revenue@1")
        # Simulate rules.py's preserved-log emit path (`rules.py:~2462`):
        # `ref` is swapped for a log pointer, `type` is kept from the
        # declared source -- `rule_origin` (and everything else
        # `build_correction_record` produced) is untouched.
        record = dict(record)
        record["source"] = {
            "type": "script",
            "ref": "preserved-log:raw/preserved/ingest-bot/2026-08-06.jsonl#L1",
        }
        assert record["rule_origin"] == "ingest-revenue@1"

        # A BARE "script" selector (legal -- "script" is not in
        # trust_graph's ref-required type set) matches any script-sourced
        # claim regardless of ref, which is exactly the case the
        # preserved-log path's ref-swap does NOT defend against on its own.
        edges = [
            {
                "domain": {"entity_type": "person", "field": "revenue"},
                "over": "script",
                "under": "witnessed",
            }
        ]
        result = process_correction_record(
            record,
            _envelope(submitter="govdb-rule"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(edges),
        )
        assert result.disposition == "deferred-lower-precedence", result.reason


class TestTrustGraphEvidenceKindUnknownAtSeams:
    """The evidence kind passed at the call site matches
    `docs/design/trust-graph.md` §2.3.1: `unknown` at both seams today, so
    an edge naming a specific evidence kind can never match."""

    def test_evidence_kind_scoped_edge_never_fires_at_seam_1(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "user:self-report",
            },
        )
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "revenue",
            "value": "500",
            "source": "api:govdb",
            "observed_at": "2026-08-06T00:00:00Z",
        }
        edges = [
            {
                "domain": {
                    "entity_type": "person",
                    "field": "revenue",
                    "evidence_kind": "document",
                },
                "over": "api:govdb",
                "under": "user",
            }
        ]
        cfg = _fields_config(revenue={"shape": "scalar", "writers": ["govdb-feed"]})
        config = _with_trust(cfg, enabled=True, edges=edges)
        result = process_correction_record(
            record,
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=config,
        )
        # The edge names an evidence kind; this claim's evidence kind is
        # `unknown` at this seam, so the edge can never match -- today's
        # ordinary rank fallback decides instead.
        assert result.disposition == "deferred-lower-precedence"
        assert result.reason == "incoming rank 3 outranked by existing rank 1"


class TestTrustGraphMalformedEdgesFailFastBeforeAnyWrite:
    """Seer finding on athenaeum#2405 (`corrections.py`, the pre-fix call site
    was `:1722`, inside the per-record loop): a malformed
    `librarian.source_trust_edges` entry must abort the WHOLE correction
    phase before any write, not raise mid-batch after earlier records have
    already been applied to disk. `run_correction_phase` now resolves and
    validates the edges once, up front, gated on the flag exactly like
    `process_correction_record`'s own per-record resolution."""

    def _noop_escalate(self, result: object, outcome: object) -> bool:
        return True

    # A selector naming type `api` with no `:ref` -- `trust_graph.parse_edge`
    # rejects this at validation time (`api` is in `_REF_REQUIRED_TYPES`).
    _MALFORMED_EDGES = [{"domain": {"entity_type": "person"}, "over": "api", "under": "user"}]

    def test_raises_and_writes_nothing(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        wiki = tmp_path / "wiki"
        page = _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "user:self-report",
            },
        )
        before_page = page.read_bytes()
        before_mtime = page.stat().st_mtime

        raw = tmp_path / "raw" / "govdb-feed"
        raw.mkdir(parents=True)
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _corrections_batch(
                {"record": "correction", "target": {"uid": "person-a"}, "value": "500"},
                submitter="govdb-feed",
                defaults={
                    "op": "set",
                    "field": "revenue",
                    "source": "api:govdb",
                    "observed_at": "2026-08-06T00:00:00Z",
                },
            )
        )
        before_batch = batch.read_bytes()

        cfg = _fields_config(revenue={"shape": "scalar", "writers": ["govdb-feed"]})
        config = _with_trust(cfg, enabled=True, edges=self._MALFORMED_EDGES)

        with pytest.raises(TrustGraphConfigError):
            run_correction_phase(
                raw_store=open_test_store.for_directory(tmp_path / "raw").store,
                wiki_store=open_test_store.for_directory(wiki).store,
                knowledge_store=open_test_store(tmp_path),
                index=wiki_index(wiki, reader=content_reader),
                config=config,
                escalate_one=self._noop_escalate,
            )

        # A test asserting only the exception type would pass even if the
        # batch had already written -- assert the store is untouched, the
        # same byte/mtime-invariance shape TestTrustDryRunReport uses.
        assert page.read_bytes() == before_page
        assert page.stat().st_mtime == before_mtime
        assert batch.read_bytes() == before_batch
        assert not (wiki / "_corrections_applied.jsonl").exists()
        assert not (tmp_path / "registry.json").exists()

    def test_flag_off_does_not_even_look_at_the_malformed_edges(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        """AC1: with the flag off, the SAME malformed edges list must not
        be resolved at all -- not raise, not warn, not read -- exactly
        today's (pre-fix) behaviour. Proves the new eager call is gated,
        not merely that it fires later for a different reason."""
        wiki = tmp_path / "wiki"
        page = _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "user:self-report",
            },
        )
        raw = tmp_path / "raw" / "govdb-feed"
        raw.mkdir(parents=True)
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _corrections_batch(
                {"record": "correction", "target": {"uid": "person-a"}, "value": "500"},
                submitter="govdb-feed",
                defaults={
                    "op": "set",
                    "field": "revenue",
                    "source": "api:govdb",
                    "observed_at": "2026-08-06T00:00:00Z",
                },
            )
        )

        cfg = _fields_config(revenue={"shape": "scalar", "writers": ["govdb-feed"]})
        config = _with_trust(cfg, enabled=False, edges=self._MALFORMED_EDGES)

        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=self._noop_escalate,
        )
        # No exception, and the batch's ordinary (non-trust) rank compare
        # ran to completion -- `api` (rank 3) is outranked by `user`
        # (rank 1), so it defers, exactly as it would with no trust keys
        # in config at all. The deferred value never gets written.
        assert summary["dispositions"].get("deferred-lower-precedence") == 1
        assert "500" not in page.read_text(encoding="utf-8")


class TestTrustPolicyModeIsReadBeforeAnyWrite:
    """athenaeum#4176, athenaeum#4177: an `active` policy that cannot be loaded stops
    the phase before it writes; `builtin`, and a `shadow` policy that cannot be
    loaded, change nothing."""

    def _run(self, root: Path, section: Any, content_reader, open_test_store: Any) -> Any:
        page = _write_page(
            root / "wiki",
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "api:govdb",
            },
        )
        raw = root / "raw" / "govdb-feed"
        raw.mkdir(parents=True)
        (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text(
            _corrections_batch(
                {"record": "correction", "target": {"uid": "person-a"}, "value": "500"},
                submitter="govdb-feed",
                defaults={
                    "op": "set",
                    "field": "revenue",
                    "source": "user:self-report",
                    "observed_at": "2026-08-06T00:00:00Z",
                },
            )
        )
        config = _fields_config(revenue={"shape": "scalar", "writers": ["govdb-feed"]})
        if section is not None:
            config = {**config, "trust_policy": section}

        def files() -> dict[str, bytes]:
            return {
                str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()
            }

        before = files()
        raised = None
        summary = None
        try:
            summary = run_correction_phase(
                raw_store=open_test_store.for_directory(root / "raw").store,
                wiki_store=open_test_store.for_directory(root / "wiki").store,
                knowledge_store=open_test_store(root),
                index=wiki_index(root / "wiki", reader=content_reader),
                config=config,
                escalate_one=lambda result, outcome: True,
            )
        except ValueError as exc:
            raised = exc
        return summary, raised, before, files(), page.read_text(encoding="utf-8")

    def test_active_stops_the_phase_and_writes_nothing(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        section = {"provider": "acme", "mode": "active"}
        _, raised, before, after, _ = self._run(tmp_path, section, content_reader, open_test_store)
        assert "trust_policy.provider names 'acme'" in str(raised)
        # No page, no ledger line, no registry: the same files, byte for byte.
        assert after == before

    @pytest.mark.parametrize("section", [{"provider": "builtin"}, {"provider": "acme"}])
    def test_builtin_and_unloadable_shadow_change_nothing(
        self,
        tmp_path: Path,
        content_reader,
        open_test_store: Any,
        monkeypatch: pytest.MonkeyPatch,
        section: dict,
    ) -> None:
        import athenaeum.trust_policy as trust_policy

        def _installed() -> list[Any]:
            assert section["provider"] != "builtin", "builtin looks nothing up"
            return []

        monkeypatch.setattr(trust_policy, "_entry_points", _installed)
        plain = self._run(tmp_path / "plain", None, content_reader, open_test_store)
        named = self._run(tmp_path / "named", section, content_reader, open_test_store)
        assert plain[1] is None and named[1] is None
        assert plain[0] == named[0]
        assert plain[0]["dispositions"] == {"applied": 1}
        assert plain[4] == named[4]
        assert "500" in named[4]


class TestTrustDryRunReport:
    """The dry-run report: read-only, works with the flag off, lists
    would-flip verdicts with their edges."""

    def _config(self, edges: list[dict]) -> dict:
        cfg = _fields_config(revenue={"shape": "scalar", "writers": ["govdb-feed"]})
        return _with_trust(cfg, enabled=False, edges=edges)  # flag OFF live

    def _store(self, tmp_path: Path) -> tuple[Path, Path, Path]:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "revenue": "100",
                "source": "user:self-report",
            },
        )
        raw = tmp_path / "raw" / "govdb-feed"
        raw.mkdir(parents=True)
        batch = raw / "20260806T030000Z-1a2b3c4d.jsonl"
        batch.write_text(
            _corrections_batch(
                {"record": "correction", "target": {"uid": "person-a"}, "value": "500"},
                submitter="govdb-feed",
                defaults={
                    "op": "set",
                    "field": "revenue",
                    "source": "api:govdb",
                    "observed_at": "2026-08-06T00:00:00Z",
                },
            )
        )
        return tmp_path / "raw", wiki, batch

    def test_lists_the_flip_with_its_edge_and_never_mutates_the_store(
        self, tmp_path: Path, open_test_store: Any
    ) -> None:
        raw_root, wiki, batch = self._store(tmp_path)
        page = wiki / "p.md"
        before_batch = batch.read_bytes()
        before_page = page.read_bytes()
        before_mtime = batch.stat().st_mtime

        edges = [
            {
                "domain": {"entity_type": "person", "field": "revenue"},
                "over": "api:govdb",
                "under": "user",
            }
        ]
        config = self._config(edges)

        report = run_trust_dryrun(store=open_test_store(tmp_path), config=config)

        assert len(report.flips) == 1
        flip = report.flips[0]
        assert flip.baseline_disposition == "deferred-lower-precedence"
        assert flip.candidate_disposition == "applied"
        assert "edge[0]" in flip.candidate_reason
        assert report.has_evidence_kind_scoped_edge is False

        # Read-only: nothing on disk changed.
        assert batch.read_bytes() == before_batch
        assert page.read_bytes() == before_page
        assert batch.stat().st_mtime == before_mtime
        assert not (wiki / "_corrections_applied.jsonl").exists()
        assert not (tmp_path / "registry.json").exists()

    def test_no_edges_configured_zero_flips(self, tmp_path: Path, open_test_store: Any) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        raw_root = tmp_path / "raw"
        raw_root.mkdir()
        report = run_trust_dryrun(store=open_test_store(tmp_path), config={})
        assert report.flips == ()
        assert report.edges == ()
        assert report.has_evidence_kind_scoped_edge is False

    def test_evidence_kind_scoped_edge_flagged_and_produces_no_flip(
        self, tmp_path: Path, open_test_store: Any
    ) -> None:
        raw_root, wiki, _batch = self._store(tmp_path)
        edges = [
            {
                "domain": {
                    "entity_type": "person",
                    "field": "revenue",
                    "evidence_kind": "document",
                },
                "over": "api:govdb",
                "under": "user",
            }
        ]
        config = self._config(edges)
        report = run_trust_dryrun(store=open_test_store(tmp_path), config=config)
        assert report.has_evidence_kind_scoped_edge is True
        assert report.flips == ()


# ---------------------------------------------------------------------------
# Witness attestation and equal-rank conflicts (issue athenaeum#2334 added an
# attestation tie-break to `decide_verdict`; it has been removed). Two layers:
#
# - `TestDecideVerdictHasNoAttestationInput`: `decide_verdict` directly --
#   it takes no attestation input, so equal rank is ordered by observed_at.
# - `TestAttestationEndToEnd`: through `process_correction_record` against
#   a real fixture witness ledger + receipt, with the source-trust and
#   witness-attestation flags on -- a `witness_ref` on the incumbent page
#   never changes the verdict.
# ---------------------------------------------------------------------------


class TestDecideVerdictHasNoAttestationInput:
    """Equal-rank conflicts are ordered by `observed_at` alone."""

    def _kwargs(self, **overrides) -> dict:
        base = dict(
            existing_source="api:apollo",
            incoming_source="api:enrichment-vendor",
            existing_value="CTO",
            incoming_value="VP Engineering",
            observed_at="2026-08-06",
            monotone=False,
            op="set",
            existing_updated="2026-08-01",
        )
        base.update(overrides)
        return base

    def test_decide_verdict_takes_no_attestation_parameter(self) -> None:
        import inspect

        assert "attestation" not in inspect.signature(decide_verdict).parameters
        with pytest.raises(TypeError):
            decide_verdict(**self._kwargs(attestation=None))

    def test_equal_rank_newer_incoming_applies(self) -> None:
        verdict, reason = decide_verdict(**self._kwargs())
        assert verdict == "apply"
        assert reason == "equal rank, newer observed_at wins"

    def test_equal_rank_older_incoming_defers(self) -> None:
        verdict, reason = decide_verdict(
            **self._kwargs(observed_at="2026-08-01", existing_updated="2026-08-06")
        )
        assert verdict == "defer"
        assert reason == "equal rank, existing is newer"


def _append_witness_line(d: Path, **overrides: object) -> Any:
    from tests import witness_helpers
    from tests.witness_helpers import canon

    defaults: dict[str, object] = {
        "kind": "turn",
        "harness": "claude-code",
        "harness_version": "1.0.0",
        "hook_version": witness_helpers.HOOK_VERSION,
        "session": "s1",
        "turn": 1,
        "prompt_id": "p1",
        "prompt_kind": "human",
        "prompt_digest": canon.digest(canon.normalize("hello")),
        "raw_digest": canon.digest("hello"),
        "prompt_chars": 5,
        "channel": "interactive",
        "resumed": False,
        "signals": {"entrypoint": "cli"},
    }
    defaults.update(overrides)
    return witness_helpers.append_line(d, **defaults)  # type: ignore[arg-type]


def _tamper_witness_line(d: Path, position: int) -> None:
    """Edits line *position*'s content in place -- the same technique
    `tests/test_witness_attestation.py::_edit_content`/`_rewrite` use --
    which surfaces as a chain break at `position + 1` (a content edit to
    line N breaks the chain AT N+1, never at N itself)."""
    from tests import witness_helpers
    from tests.fixtures.witness_append_only_guard import unprotect_for_tamper
    from tests.witness_helpers import canon

    names = witness_helpers.list_partitions(d)
    assert len(names) == 1
    partition = unprotect_for_tamper(d / names[0])
    lines = [ln for ln in partition.read_bytes().split(b"\n") if ln.strip()]
    objs = [json.loads(ln) for ln in lines]
    objs[position]["prompt_chars"] = 999999
    partition.write_bytes(b"".join(canon.canonical_json(o) + b"\n" for o in objs))


def _write_receipt(store: Any, **overrides: object) -> ReceiptEntry:
    defaults: dict[str, object] = dict(
        origin_scope="wiki",
        memory_digest="unused-for-this-join",
        channel="witnessed",
        recorded_at="2026-08-01T00:00:00Z",
        witness_tag="typed",
    )
    defaults.update(overrides)
    entry = ReceiptEntry(**defaults)  # type: ignore[arg-type]
    d = ledger_dir(store)
    d.mkdir(parents=True, exist_ok=True)
    month = entry.recorded_at[:7]
    path = d / f"{month}.jsonl"
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry.to_dict()) + "\n")
    return entry


class TestAttestationEndToEnd:
    """Through `process_correction_record` against a fixture witness ledger
    + receipt, with source trust on: an attested incumbent page is ordered
    against an equal-rank incoming claim by `observed_at` alone."""

    def _config(self, *, witness_attestation: bool = False) -> dict:
        cfg = _fields_config(payout_amount={"shape": "scalar", "writers": ["govdb-feed"]})
        cfg = _with_trust(cfg, enabled=True, edges=[])
        if witness_attestation:
            cfg["librarian"]["witness_attestation_enabled"] = True
        return cfg

    def _record(self, **overrides: object) -> dict:
        record = {
            "record": "correction",
            "target": {"uid": "person-a"},
            "op": "set",
            "field": "payout_amount",
            "value": "999",
            "source": "witnessed:s1#turn1",
            "observed_at": "2026-08-01T00:00:00Z",
        }
        record.update(overrides)
        return record

    def test_verified_anchored_intact_attestation_loses_to_a_newer_incoming_date(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, open_test_store: Any
    ) -> None:
        """The EXISTING claim is `witnessed:`, strongly attested and
        chain-intact. An incoming claim of the SAME rank with a NEWER
        `observed_at` still applies: attestation is not a tie-break."""
        witness_dir = tmp_path / "witness"
        line = _append_witness_line(witness_dir)
        witness_ref = f"{line.ledger_id}:{line.seq}"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))

        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "payout_amount": "100",
                "source": "witnessed:s1#turn1",
                "source_type": "witnessed",
                "witness_ref": witness_ref,
                "updated": "2026-08-01",
            },
        )
        _write_receipt(
            open_test_store(wiki.parent),
            witness_ref=witness_ref,
            witness_strength_verified="hardware",
            witness_anchor_source="sentry",
        )

        result = process_correction_record(
            self._record(source="witnessed:s1#turn1", observed_at="2026-09-01T00:00:00Z"),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert result.reason == "equal rank, newer observed_at wins"

    def test_unverified_attestation_has_no_effect_observed_at_decides(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, open_test_store: Any
    ) -> None:
        """The SAME setup, but the receipt's strength is `"none"`
        (unverified) -- the newer incoming date wins."""
        witness_dir = tmp_path / "witness"
        line = _append_witness_line(witness_dir)
        witness_ref = f"{line.ledger_id}:{line.seq}"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))

        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "payout_amount": "100",
                "source": "witnessed:s1#turn1",
                "source_type": "witnessed",
                "witness_ref": witness_ref,
                "updated": "2026-08-01",
            },
        )
        _write_receipt(
            open_test_store(wiki.parent),
            witness_ref=witness_ref,
            witness_strength_verified="none",
            witness_anchor_source="sentry",
        )

        result = process_correction_record(
            self._record(source="witnessed:s1#turn1", observed_at="2026-09-01T00:00:00Z"),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert "newer observed_at wins" in result.reason

    def test_broken_chain_incumbent_loses_to_a_newer_incoming_date(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, open_test_store: Any
    ) -> None:
        """Same strong receipt as the first test, but the ledger's chain
        has since broken -- observed_at decides, as it does for every
        equal-rank conflict."""
        witness_dir = tmp_path / "witness"
        line0 = _append_witness_line(witness_dir, prompt_id="p0", turn=0)
        line1 = _append_witness_line(witness_dir, prompt_id="p1", turn=1)
        _tamper_witness_line(witness_dir, 0)  # breaks the chain AT line1's seq
        witness_ref = f"{line0.ledger_id}:{line0.seq}"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))
        assert line1.seq == line0.seq + 1  # sanity: the tamper target precedes line1

        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "payout_amount": "100",
                "source": "witnessed:s1#turn1",
                "source_type": "witnessed",
                "witness_ref": witness_ref,
                "updated": "2026-08-01",
            },
        )
        _write_receipt(
            open_test_store(wiki.parent),
            witness_ref=witness_ref,
            witness_strength_verified="hardware",
            witness_anchor_source="sentry",
        )

        result = process_correction_record(
            self._record(source="witnessed:s1#turn1", observed_at="2026-09-01T00:00:00Z"),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert "newer observed_at wins" in result.reason
        assert "attestation" not in result.reason

    def test_no_ledger_at_all_is_byte_identical_to_flag_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """No ledger directory exists at all and no claim carries a
        `witness_ref`: rank decides, with no crash from the missing
        ledger dir."""
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path / "no-such-ledger-dir"))

        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "payout_amount": "100",
                "source": "user:self-report",
            },
        )
        result = process_correction_record(
            self._record(source="api:govdb", observed_at="2026-09-01T00:00:00Z"),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "deferred-lower-precedence"
        assert result.reason == "incoming rank 3 outranked by existing rank 1"

    def test_witness_ref_with_no_live_ledger_is_byte_identical_to_flag_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, open_test_store: Any
    ) -> None:
        """A claim carries a `witness_ref` and a receipt exists for it, but
        the LOCAL ledger directory has no partitions at all. The newer
        incoming date wins, as on the unwitnessed path."""
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(tmp_path / "no-such-ledger-dir"))
        witness_ref = "pw-0000000000000000:1"

        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "payout_amount": "100",
                "source": "witnessed:s1#turn1",
                "source_type": "witnessed",
                "witness_ref": witness_ref,
                "updated": "2026-08-01",
            },
        )
        _write_receipt(
            open_test_store(wiki.parent),
            witness_ref=witness_ref,
            witness_strength_verified="hardware",
            witness_anchor_source="sentry",
        )

        result = process_correction_record(
            self._record(source="witnessed:s1#turn1", observed_at="2026-09-01T00:00:00Z"),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert "newer observed_at wins" in result.reason
        assert "attestation" not in result.reason

    def test_witness_ref_naming_a_foreign_ledger_is_byte_identical_to_flag_off(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, open_test_store: Any
    ) -> None:
        """The LOCAL ledger is present and intact, but the claim's
        `witness_ref` names a DIFFERENT ledger_id. The newer incoming date
        wins, as on the unwitnessed path."""
        local_witness_dir = tmp_path / "witness-local"
        _append_witness_line(local_witness_dir)  # local ledger: present, intact
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(local_witness_dir))

        foreign_witness_dir = tmp_path / "witness-foreign"
        foreign_line = _append_witness_line(foreign_witness_dir)
        witness_ref = f"{foreign_line.ledger_id}:{foreign_line.seq}"

        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "payout_amount": "100",
                "source": "witnessed:s1#turn1",
                "source_type": "witnessed",
                "witness_ref": witness_ref,
                "updated": "2026-08-01",
            },
        )
        _write_receipt(
            open_test_store(wiki.parent),
            witness_ref=witness_ref,
            witness_strength_verified="hardware",
            witness_anchor_source="sentry",
        )

        result = process_correction_record(
            self._record(source="witnessed:s1#turn1", observed_at="2026-09-01T00:00:00Z"),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(),
        )
        assert result.disposition == "applied"
        assert "newer observed_at wins" in result.reason
        assert "attestation" not in result.reason

    def _attested_incumbent(
        self, tmp_path: Path, store: Any, monkeypatch: pytest.MonkeyPatch, *, updated: str
    ) -> Path:
        """A `witnessed:` incumbent page with the strongest attestation the
        fixtures can give it: verified `hardware` strength, a third-party
        anchor, and an intact local chain naming the same ledger."""
        witness_dir = tmp_path / "witness"
        line = _append_witness_line(witness_dir)
        witness_ref = f"{line.ledger_id}:{line.seq}"
        monkeypatch.setenv("ATHENAEUM_WITNESS_DIR", str(witness_dir))

        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "p.md",
            {
                "uid": "person-a",
                "type": "person",
                "name": "A",
                "payout_amount": "100",
                "source": "witnessed:s1#turn1",
                "source_type": "witnessed",
                "witness_ref": witness_ref,
                "updated": updated,
            },
        )
        _write_receipt(
            store,
            witness_ref=witness_ref,
            witness_strength_verified="hardware",
            witness_anchor_source="sentry",
        )
        return wiki

    def test_newer_equal_rank_claim_applies_over_attested_incumbent_with_both_flags_on(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, open_test_store: Any
    ) -> None:
        """Regression: with source trust AND witness attestation both on, a
        newer claim of the same rank replaces a strongly attested incumbent,
        and the page is written."""
        wiki = self._attested_incumbent(
            tmp_path, open_test_store(tmp_path), monkeypatch, updated="2026-08-01"
        )

        result = process_correction_record(
            self._record(source="user:self-report", observed_at="2026-09-01T00:00:00Z"),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(witness_attestation=True),
            dry_run=False,
        )
        assert result.disposition == "applied"
        assert result.reason == "equal rank, newer observed_at wins"
        meta, _body = parse_frontmatter((wiki / "p.md").read_text(encoding="utf-8"))
        assert str(meta["payout_amount"]) == "999"

    def test_older_equal_rank_claim_defers_on_date_not_attestation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, open_test_store: Any
    ) -> None:
        """The mirror case: an OLDER claim of the same rank defers to the
        attested incumbent because the incumbent is newer -- the reason
        names the date, never attestation."""
        wiki = self._attested_incumbent(
            tmp_path, open_test_store(tmp_path), monkeypatch, updated="2026-10-01"
        )

        result = process_correction_record(
            self._record(source="user:self-report", observed_at="2026-09-01T00:00:00Z"),
            _envelope(submitter="govdb-feed"),
            index=wiki_index(wiki, reader=content_reader),
            store=_store(tmp_path),
            registry_entities={},
            config=self._config(witness_attestation=True),
        )
        assert result.disposition == "deferred-lower-precedence"
        assert result.reason == "equal rank, existing is newer"


# ---------------------------------------------------------------------------
# athenaeum#3995: a batch's cost must not grow with the size of the contacts
# surface. Resolving an `email` handle, and reading a routed field's record by
# uid, each scanned the whole surface once PER RECORD; the run now shares one
# index per surface.
# ---------------------------------------------------------------------------


class TestSurfaceScanPerBatchNotPerRecord:
    _W = "contact-linker"

    def _config(self) -> dict:
        return {
            "storage": {
                "mapping": {"pii": "excluded"},
                "routes": [{"page_type": "person", "fields": _CF, "to": ["excluded"]}],
            },
            "librarian": {
                "hold_unscreened_raw": False,
                "corrections": {
                    "fields": {
                        "gmail_last_message_date": {"shape": "scalar", "writers": [self._W]},
                        "emails": {"shape": "list", "writers": [self._W]},
                    }
                },
            },
        }

    def _seed(self, tmp_path: Path, store: Any, n_people: int) -> dict:
        _git_init(tmp_path)
        config = self._config()
        for i in range(n_people):
            _write_page(
                tmp_path / "wiki", f"p{i}.md", {"uid": f"p{i}", "type": "person", "name": f"P {i}"}
            )
            _write_contact_record(
                store,
                config,
                f"p{i}-contact.md",
                uid=f"p{i}",
                emails=[f"p{i}@example.org"],
            )
        return config

    @staticmethod
    def _record(target: dict, field: str, value: str, op: str = "set") -> dict:
        return {
            "record": "correction",
            "target": target,
            "op": op,
            "field": field,
            "value": value,
            "source": "script:contact-linker",
            "observed_at": "2026-12-01T00:00:00Z",
        }

    def _run_batch(
        self, tmp_path: Path, store: Any, config: dict, records: list[dict], content_reader
    ):
        raw = tmp_path / "raw" / self._W
        raw.mkdir(parents=True, exist_ok=True)
        batch = raw / "20261201T000000Z-3995aaaa.jsonl"
        batch.write_text(
            _corrections_batch(*records, submitter=self._W, batch_id="20261201T000000Z-3995aaaa")
        )
        ((path, source, envelope),) = find_correction_batches(store)
        return process_batch_file(
            path,
            envelope,
            source,
            index=wiki_index(tmp_path / "wiki", reader=content_reader),
            store=_store(tmp_path),
            config=config,
            registry_entities={},
        )

    def _count_scans(self, monkeypatch: pytest.MonkeyPatch) -> list[int]:
        calls = [0]
        real = pii.iter_contact_records

        def _counting(root: Path) -> list[Path]:
            calls[0] += 1
            return real(root)

        monkeypatch.setattr(pii, "iter_contact_records", _counting)
        return calls

    @pytest.mark.parametrize(
        "make_target, field",
        [
            (lambda i: {"type": "person", "handle": {"email": f"p{i}@example.org"}},
             "gmail_last_message_date"),
            (lambda i: {"uid": f"p{i}"}, "emails"),
        ],
        ids=["email-handle", "routed-field-by-uid"],
    )
    def test_scans_do_not_grow_with_the_number_of_records(
        self,
        tmp_path: Path,
        content_reader,
        monkeypatch: pytest.MonkeyPatch,
        make_target,
        field,
        open_test_store: Any,
    ) -> None:
        scans = self._count_scans(monkeypatch)
        counts = []
        for n in (2, 12):
            root = tmp_path / f"n{n}"
            root.mkdir()
            config = self._seed(root, open_test_store(root), 12)
            records = [
                self._record(make_target(i), field, f"new-{i}@example.org", op="add")
                if field == "emails"
                else self._record(make_target(i), field, "2026-12-01T00:00:00Z")
                for i in range(n)
            ]
            scans[0] = 0
            outcome = self._run_batch(root, open_test_store(root), config, records, content_reader)
            assert all(
                r.disposition in ("applied", "routed-elsewhere") for r in outcome.results
            ), [(r.disposition, r.reason) for r in outcome.results]
            counts.append(scans[0])
        # One scan per surface for the batch, whatever the batch size: before
        # athenaeum#3995 this was one (or two) per record.
        assert counts[0] == counts[1], counts
        assert counts[1] <= 2, counts

    def test_an_address_added_earlier_in_the_batch_resolves_later_in_it(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        config = self._seed(tmp_path, open_test_store(tmp_path), 3)
        outcome = self._run_batch(
            tmp_path,
            open_test_store(tmp_path),
            config,
            [
                # Warm the index before the write, so a stale index would miss it.
                self._record(
                    {"type": "person", "handle": {"email": "p0@example.org"}},
                    "gmail_last_message_date",
                    "2026-12-01T00:00:00Z",
                ),
                self._record({"uid": "p1"}, "emails", "new@example.org", op="add"),
                self._record(
                    {"type": "person", "handle": {"email": "new@example.org"}},
                    "gmail_last_message_date",
                    "2026-12-02T00:00:00Z",
                ),
            ],
            content_reader,
        )
        assert [r.disposition for r in outcome.results] == [
            "applied",
            "routed-elsewhere",
            "applied",
        ], [(r.disposition, r.reason) for r in outcome.results]
        assert "2026-12-02T00:00:00Z" in (tmp_path / "wiki" / "p1.md").read_text()

    def test_an_address_removed_earlier_in_the_batch_no_longer_resolves(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        config = self._seed(tmp_path, open_test_store(tmp_path), 3)
        outcome = self._run_batch(
            tmp_path,
            open_test_store(tmp_path),
            config,
            [
                self._record(
                    {"type": "person", "handle": {"email": "p2@example.org"}},
                    "gmail_last_message_date",
                    "2026-12-01T00:00:00Z",
                ),
                self._record({"uid": "p2"}, "emails", "p2@example.org", op="remove"),
                self._record(
                    {"type": "person", "handle": {"email": "p2@example.org"}},
                    "gmail_last_message_date",
                    "2026-12-02T00:00:00Z",
                ),
            ],
            content_reader,
        )
        dispositions = [r.disposition for r in outcome.results]
        assert dispositions[:2] == ["applied", "routed-elsewhere"], dispositions
        assert dispositions[2] == "parked", (dispositions, outcome.results[2].reason)
        assert "2026-12-02T00:00:00Z" not in (tmp_path / "wiki" / "p2.md").read_text()

    def test_a_minted_record_is_found_by_a_later_record_for_the_same_uid(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        # p0 has a page but no contact record: the first routed write mints one,
        # and the second must merge onto it rather than mint over it.
        config = self._config()
        _git_init(tmp_path)
        _write_page(tmp_path / "wiki", "p0.md", {"uid": "p0", "type": "person", "name": "P 0"})
        _write_contact_record(
            open_test_store(tmp_path), config, "other.md", uid="other", emails=["o@example.org"]
        )
        outcome = self._run_batch(
            tmp_path,
            open_test_store(tmp_path),
            config,
            [
                self._record({"uid": "p0"}, "emails", "a@example.org", op="add"),
                self._record({"uid": "p0"}, "emails", "b@example.org", op="add"),
            ],
            content_reader,
        )
        assert [r.disposition for r in outcome.results] == ["routed-elsewhere"] * 2
        surface = pii.contacts_surface_root(open_test_store(tmp_path), config)
        records = [p for p in pii.iter_contact_records(surface) if p.name != "other.md"]
        assert len(records) == 1, records
        listed = pii.read_bounce_record(records[0]).get("emails")
        assert listed == ["a@example.org", "b@example.org"]


class TestSurfaceRecordIndexes:
    def test_one_index_per_surface_whatever_the_spelling_of_its_root(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "surface").mkdir()
        indexes = SurfaceRecordIndexes()
        first = indexes.for_root(tmp_path / "surface")
        assert indexes.for_root(tmp_path / "surface" / ".." / "surface") is first

    def test_a_write_to_a_surface_never_looked_up_creates_no_index(
        self, tmp_path: Path
    ) -> None:
        indexes = SurfaceRecordIndexes()
        indexes.note_write(tmp_path, tmp_path / "x.md")
        assert indexes._by_root == {}


class TestOrderBatchesBySource:
    @staticmethod
    def _b(name: str, source: str) -> tuple[Path, str, dict]:
        return (Path("/raw") / source / name, source, {})

    def test_round_robin_across_sources_oldest_first_within_each(self) -> None:
        deep = [self._b(f"2026120{d}T000000Z-aaaaaaaa.jsonl", "voltaire") for d in range(1, 6)]
        lone = self._b("20261209T000000Z-bbbbbbbb.jsonl", "apollo-enrich")
        mid = [self._b(f"2026120{d}T120000Z-cccccccc.jsonl", "contact-sync") for d in (2, 3)]
        ordered = order_batches_by_source([*reversed(deep), lone, *mid])
        assert [(c[1], c[0].name[:11]) for c in ordered] == [
            ("voltaire", "20261201T00"),
            ("contact-sync", "20261202T12"),
            ("apollo-enrich", "20261209T00"),
            ("voltaire", "20261202T00"),
            ("contact-sync", "20261203T12"),
            ("voltaire", "20261203T00"),
            ("voltaire", "20261204T00"),
            ("voltaire", "20261205T00"),
        ]

    def test_a_single_batch_source_is_processed_in_one_pass_behind_a_deep_backlog(
        self, tmp_path: Path, content_reader, open_test_store: Any
    ) -> None:
        _git_init(tmp_path)
        wiki = tmp_path / "wiki"
        _write_page(wiki, "p.md", {"uid": "person-a", "type": "person", "name": "A"})
        config = {
            "librarian": {
                "corrections": {
                    "fields": {
                        "backlinks": {"shape": "list", "writers": ["deep", "lone"]}
                    },
                    # Room for two batches this pass, out of eleven.
                    "max_records_per_run": 2,
                }
            }
        }

        def _write(source: str, stamp: str, value: str) -> Path:
            raw = tmp_path / "raw" / source
            raw.mkdir(parents=True, exist_ok=True)
            batch_id = f"{stamp}-1a2b3c4d"
            path = raw / f"{batch_id}.jsonl"
            path.write_text(
                _corrections_batch(
                    {
                        "record": "correction",
                        "target": {"uid": "person-a"},
                        "op": "add",
                        "field": "backlinks",
                        "value": value,
                        "source": f"script:{source}",
                        "observed_at": "2026-12-01T00:00:00Z",
                    },
                    submitter=source,
                    batch_id=batch_id,
                )
            )
            return path

        for day in range(1, 11):
            _write("deep", f"202612{day:02d}T000000Z", f"deep-{day}")
        lone = _write("lone", "20261215T000000Z", "lone-1")

        summary = run_correction_phase(
            raw_store=open_test_store.for_directory(tmp_path / "raw").store,
            wiki_store=open_test_store.for_directory(wiki).store,
            knowledge_store=open_test_store(tmp_path),
            index=wiki_index(wiki, reader=content_reader),
            config=config,
            escalate_one=lambda r, o: True,
        )

        assert summary["batches_processed"] == 2, summary
        assert summary["batches_carried_over"] == 9, summary
        assert not lone.exists()  # applied and retired in this pass
        assert "lone-1" in (wiki / "p.md").read_text()
