# SPDX-License-Identifier: Apache-2.0
"""Tests for athenaeum.provenance — per-claim source parsing/validation."""
from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.merge_provenance import (
    MERGE_PROVENANCE_VERSION,
    build_merge_provenance_record,
    read_merge_provenance,
    record_merge_provenance,
)
from athenaeum.provenance import (
    SourceRef,
    parse_per_value_field_sources,
    parse_source,
    resolve_remember_extras,
    resolve_remember_sources,
    validate_field_sources,
    validate_source_value,
)


class TestParseSourceScalar:
    def test_simple_scalar(self) -> None:
        ref = parse_source("api:apollo")
        assert isinstance(ref, SourceRef)
        assert ref.type == "api"
        assert ref.ref == "apollo"

    def test_scalar_with_colons_in_ref(self) -> None:
        # ref segment is permissive — colons allowed after the first split.
        ref = parse_source("claude:session-2026-05-08:turn-3")
        assert ref.type == "claude"
        assert ref.ref == "session-2026-05-08:turn-3"

    def test_scalar_with_dashes_in_type(self) -> None:
        ref = parse_source("manual-import:contacts-2026-04")
        assert ref.type == "manual-import"
        assert ref.ref == "contacts-2026-04"

    @pytest.mark.parametrize(
        "bad",
        [
            ":missing-type",
            "type:",
            "Type:has-uppercase",
            "1numeric:start",
            "type:has\nnewline",
            "Has-Uppercase",  # uppercase rejected
            "extended-tier-build",  # legacy bare-slug form retired in athenaeum#97
            "warm-network-detect",  # legacy bare-slug form retired in athenaeum#97
            "has spaces",
            "",  # empty
            "type:   ",  # whitespace-only ref
            "api:apollo ",  # trailing whitespace on typed form
            " api:apollo",  # leading whitespace
        ],
    )
    def test_malformed_scalar_raises(self, bad: str) -> None:
        with pytest.raises(ValueError):
            parse_source(bad)

    def test_legacy_bare_slug_retired(self) -> None:
        # Legacy bare-slug form retired post-athenaeum#97 (live tree migrated
        # 15,403 wikis to `script:<slug>` on 2026-05-09). The parser now
        # rejects bare slugs with a helpful pointer to the typed form.
        with pytest.raises(ValueError, match="typed"):
            parse_source("extended-tier-build")

    def test_typed_form_post_migration(self) -> None:
        # Idempotency check: the typed form that athenaeum#97 migrates to must
        # round-trip cleanly through parse_source.
        typed = parse_source("script:extended-tier-build")
        assert typed.type == "script"
        assert typed.ref == "extended-tier-build"


class TestParseSourceStructured:
    def test_minimal_dict(self) -> None:
        ref = parse_source({"type": "api", "ref": "apollo"})
        assert ref.type == "api"
        assert ref.ref == "apollo"
        assert ref.ts is None
        assert ref.confidence is None

    def test_full_dict(self) -> None:
        ref = parse_source(
            {
                "type": "api",
                "ref": "apollo",
                "ts": "2026-05-07T12:00:00Z",
                "confidence": 0.92,
                "notes": "bulk_match endpoint",
            }
        )
        assert ref.confidence == 0.92
        assert ref.notes == "bulk_match endpoint"

    def test_unknown_extra_keys_rejected(self) -> None:
        with pytest.raises(ValueError):
            parse_source({"type": "api", "ref": "x", "ssource": "typo"})

    def test_extra_keys_forbid_explicit(self) -> None:
        # Explicit Quine-flagged case: extra="forbid" must reject any
        # unknown key on the structured form, not just typos.
        with pytest.raises(ValueError):
            parse_source({"type": "api", "ref": "x", "extra_key": "y"})

    def test_missing_required_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_source({"type": "api"})

    def test_confidence_out_of_range_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_source({"type": "api", "ref": "x", "confidence": 1.5})


class TestParseSourceNone:
    def test_none_passes_through(self) -> None:
        assert parse_source(None) is None

    def test_unsupported_type_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_source(42)


class TestValidateSourceValue:
    def test_returns_original_scalar_unchanged(self) -> None:
        # Round-trip fidelity: validator must not normalize scalar to dict.
        assert validate_source_value("api:apollo") == "api:apollo"

    def test_returns_original_dict_unchanged(self) -> None:
        d = {"type": "api", "ref": "apollo"}
        assert validate_source_value(d) is d

    def test_none_passes(self) -> None:
        assert validate_source_value(None) is None

    def test_malformed_raises(self) -> None:
        with pytest.raises(ValueError):
            validate_source_value("Has-Uppercase")  # malformed

    def test_legacy_bare_slug_rejected(self) -> None:
        # Post-athenaeum#97: legacy bare-slug form no longer validates.
        with pytest.raises(ValueError):
            validate_source_value("extended-tier-build")


class TestValidateFieldSources:
    def test_dict_of_scalars(self) -> None:
        v = {"emails": "api:apollo", "current_title": "linkedin:nadia"}
        assert validate_field_sources(v) is v

    def test_dict_of_mixed(self) -> None:
        v = {
            "emails": "api:apollo",
            "phone": {"type": "manual", "ref": "vcard-import-2026-04"},
        }
        assert validate_field_sources(v) is v

    def test_none_passes(self) -> None:
        assert validate_field_sources(None) is None

    def test_non_dict_raises(self) -> None:
        with pytest.raises(ValueError):
            validate_field_sources("api:apollo")

    def test_bad_inner_value_raises(self) -> None:
        with pytest.raises(ValueError):
            validate_field_sources({"emails": "Has-Uppercase"})

    def test_empty_key_raises(self) -> None:
        with pytest.raises(ValueError):
            validate_field_sources({"": "api:apollo"})


class TestPerValueFieldSources:
    """Per-value list-of-records shape for list fields (issue athenaeum#102)."""

    def test_parse_basic_per_value_list(self) -> None:
        v = [
            {"value": "a@example.com", "source": "api:apollo:2026-04-29"},
            {"value": "b@example.net", "source": "linkedin:tristankromer"},
        ]
        assert parse_per_value_field_sources(v) is v

    def test_parse_per_value_with_dict_source(self) -> None:
        v = [
            {
                "value": "a@example.com",
                "source": {"type": "api", "ref": "apollo", "confidence": 0.9},
            },
        ]
        assert parse_per_value_field_sources(v) is v

    def test_parse_per_value_dict_value(self) -> None:
        # value can be a dict (employment_history shape, §2.2)
        v = [
            {
                "value": {"company": "Kromatic", "title": "Founder"},
                "source": "api:apollo:2026-04-29",
            },
        ]
        assert parse_per_value_field_sources(v) is v

    def test_empty_list_accepted(self) -> None:
        assert parse_per_value_field_sources([]) == []

    def test_missing_value_key_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_per_value_field_sources([{"source": "api:apollo"}])

    def test_missing_source_key_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_per_value_field_sources([{"value": "a@example.com"}])

    def test_extra_keys_rejected(self) -> None:
        with pytest.raises(ValueError):
            parse_per_value_field_sources(
                [{"value": "a@example.com", "source": "api:apollo", "ts": "2026"}]
            )

    def test_bad_source_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_per_value_field_sources(
                [{"value": "a@example.com", "source": "Has-Uppercase"}]
            )

    def test_non_list_raises(self) -> None:
        with pytest.raises(ValueError):
            parse_per_value_field_sources({"value": "a@example.com", "source": "api:apollo"})

    def test_validate_field_sources_accepts_per_value(self) -> None:
        v = {
            "emails": [
                {"value": "a@example.com", "source": "api:apollo:2026"},
                {"value": "b@example.net", "source": "linkedin:foo"},
            ]
        }
        assert validate_field_sources(v) is v

    def test_validate_field_sources_mixed_legacy_and_per_value(self) -> None:
        # Same map can carry legacy scalar (current_title) and per-value
        # list (emails) entries — readers must accept both.
        v = {
            "current_title": "linkedin:foo",
            "emails": [
                {"value": "a@example.com", "source": "api:apollo:2026"},
            ],
        }
        assert validate_field_sources(v) is v

    def test_validate_field_sources_per_value_invalid_record(self) -> None:
        with pytest.raises(ValueError):
            validate_field_sources({"emails": [{"value": "a@example.com"}]})  # missing source


class TestSourceRefToScalar:
    def test_round_trip(self) -> None:
        ref = parse_source("api:apollo")
        assert ref.to_scalar() == "api:apollo"


class TestResolveRememberSources:
    """Disambiguation helper for MCP ``remember(sources=...)`` (issue athenaeum#96).

    Locks design-lock §4 in ``docs/design/provenance-shape.md``: explicit
    ``_source`` / ``_field_sources`` wrappers; the bare-dict heuristic
    is removed; bare scalar shorthand stays.
    """

    def test_none_returns_both_none(self) -> None:
        assert resolve_remember_sources(None) == (None, None)

    def test_bare_scalar(self) -> None:
        ws, fs = resolve_remember_sources("api:apollo:2026-04-29")
        assert ws == "api:apollo:2026-04-29"
        assert fs is None

    def test_source_wrapper_structured(self) -> None:
        payload = {"_source": {"type": "api", "ref": "apollo"}}
        ws, fs = resolve_remember_sources(payload)
        assert ws == {"type": "api", "ref": "apollo"}
        assert fs is None

    def test_field_sources_wrapper(self) -> None:
        payload = {"_field_sources": {"emails": "api:apollo:2026-04-29"}}
        ws, fs = resolve_remember_sources(payload)
        assert ws is None
        assert fs == {"emails": "api:apollo:2026-04-29"}

    def test_both_wrappers(self) -> None:
        payload = {
            "_source": "api:apollo:2026-04-29",
            "_field_sources": {"linkedin_url": "linkedin:tristankromer"},
        }
        ws, fs = resolve_remember_sources(payload)
        assert ws == "api:apollo:2026-04-29"
        assert fs == {"linkedin_url": "linkedin:tristankromer"}

    def test_pathological_bare_type_ref_rejected(self) -> None:
        # Locked pathological case from issue athenaeum#96: bare dict whose user
        # fields happen to be named ``type`` / ``ref``.
        with pytest.raises(ValueError, match="_field_sources"):
            resolve_remember_sources({"type": "api:x", "ref": "linkedin:y"})

    def test_pathological_via_field_sources_wrapper_works(self) -> None:
        payload = {"_field_sources": {"type": "api:x", "ref": "linkedin:y"}}
        ws, fs = resolve_remember_sources(payload)
        assert ws is None
        assert fs == {"type": "api:x", "ref": "linkedin:y"}

    def test_bare_dict_without_wrappers_rejected(self) -> None:
        with pytest.raises(ValueError, match="_field_sources"):
            resolve_remember_sources({"emails": "api:apollo:2026-04-29"})

    def test_wrong_type_rejected(self) -> None:
        with pytest.raises(TypeError):
            resolve_remember_sources(42)

    def test_empty_dict_rejected(self) -> None:
        with pytest.raises(ValueError, match="_field_sources"):
            resolve_remember_sources({})

    def test_mixed_unknown_key_rejected(self) -> None:
        with pytest.raises(ValueError, match="_field_sources"):
            resolve_remember_sources({"_source": "api:x:y", "stray": "junk"})

    def test_field_sources_value_not_dict_rejected(self) -> None:
        with pytest.raises(ValueError):
            resolve_remember_sources({"_field_sources": "not-a-dict"})

    def test_invalid_inner_source_rejected(self) -> None:
        with pytest.raises(ValueError):
            resolve_remember_sources({"_source": "Has-Uppercase"})


class TestResolveRememberExtras:
    """Channel-split extras on ``remember(sources=...)`` (issue athenaeum#326).

    Locks §10 in ``docs/design/provenance-shape.md`` — the ``_source_type`` /
    ``_source_ref`` / ``_model`` / ``_on_behalf_of`` / ``_asserter``
    wrappers extract into frontmatter keys under their sans-underscore
    names. Same fail-open discipline as ``resolve_remember_sources``.
    """

    def test_none_and_scalar_return_empty(self) -> None:
        assert resolve_remember_extras(None) == {}
        assert resolve_remember_extras("api:apollo:2026-05-09") == {}

    def test_empty_dict_returns_empty_extras(self) -> None:
        # An empty dict is rejected by resolve_remember_sources, but this
        # helper is validation-only for the extras subset. If the caller
        # gave us an empty dict, no extras is a reasonable interpretation.
        assert resolve_remember_extras({"_source": "api:apollo"}) == {}

    def test_source_type_and_ref_extracted(self) -> None:
        extras = resolve_remember_extras(
            {"_source_type": "model-prior", "_source_ref": "claude-opus-4-7:prior"}
        )
        assert extras == {
            "source_type": "model-prior",
            "source_ref": "claude-opus-4-7:prior",
        }

    def test_model_and_on_behalf_of_extracted(self) -> None:
        extras = resolve_remember_extras(
            {"_model": "claude-opus-4-7", "_on_behalf_of": "alice"}
        )
        assert extras == {"model": "claude-opus-4-7", "on_behalf_of": "alice"}

    def test_asserter_block_extracted_verbatim(self) -> None:
        asserter = {
            "type": "person",
            "iss": "https://accounts.google.com",
            "sub": "1076",
            "email": "alice@example.com",
        }
        extras = resolve_remember_extras({"_asserter": asserter})
        # Verbatim carry — the read-side parser normalizes on load, not
        # here; round-trip fidelity beats normalization at the boundary.
        assert extras == {"asserter": asserter}

    def test_asserter_must_be_dict(self) -> None:
        with pytest.raises(ValueError, match="_asserter"):
            resolve_remember_extras({"_asserter": "not-a-dict"})

    def test_source_type_and_asserter_via_resolve_remember_sources_validated(
        self,
    ) -> None:
        # `resolve_remember_sources` accepts the new wrapper keys AND
        # validates them (asserter must be a dict). Extras aren't in the
        # returned tuple but the validation gate fires.
        ws, fs = resolve_remember_sources(
            {"_source_type": "model-prior", "_source_ref": "claude:prior"}
        )
        assert ws is None
        assert fs is None
        with pytest.raises(ValueError, match="_asserter"):
            resolve_remember_sources({"_asserter": "not-a-dict"})

    def test_unknown_wrapper_key_still_rejected(self) -> None:
        with pytest.raises(ValueError, match="_field_sources|_asserter|_source"):
            resolve_remember_sources({"_source": "api:x:y", "_bogus": "junk"})


# ---------------------------------------------------------------------------
# Merge-provenance ledger — issue athenaeum#716 (lane 716-B) extensions.
#
# The fold-specific lifecycle (writing one via pending_merges._apply_fold_
# into_existing, the tombstone, the widening) is covered end to end in
# tests/test_merge_fold_write_paths.py; these are the module's OWN unit
# tests for the record builder / reader contract in isolation.
# ---------------------------------------------------------------------------


class TestMergeProvenanceReversalFields:
    def test_version_bumped_to_2(self) -> None:
        assert MERGE_PROVENANCE_VERSION == 2

    def test_create_merged_shaped_record_omits_fold_only_keys(self) -> None:
        """A `create-merged` caller passes none of the five new kwargs —
        the record must OMIT them entirely (not write them as null), so a
        v1-shaped reader sees a byte-identical record to before this issue."""
        record = build_merge_provenance_record(
            merge_id="m1",
            write_kind="create-merged",
            canonical_slug="topic",
            source_paths=["a.md", "b.md"],
        )
        assert record["v"] == 2
        for key in (
            "folded_sources",
            "aliases_added",
            "links_rewritten",
            "canonical_content_hash",
            "coordinates_widened",
        ):
            assert key not in record

    def test_fold_shaped_record_carries_all_five_reversal_fields(self) -> None:
        record = build_merge_provenance_record(
            merge_id="m1",
            write_kind="fold-into-existing",
            canonical_slug="canonical",
            source_paths=["old-a.md"],
            folded_sources=["old-a.md"],
            aliases_added=["old-a"],
            links_rewritten=[
                {"path": "referrer.md", "from_slug": "old-a", "to_slug": "canonical"}
            ],
            canonical_content_hash="deadbeef",
            coordinates_widened={"scope": "org"},
        )
        assert record["folded_sources"] == ["old-a.md"]
        assert record["aliases_added"] == ["old-a"]
        assert record["links_rewritten"] == [
            {"path": "referrer.md", "from_slug": "old-a", "to_slug": "canonical"}
        ]
        assert record["canonical_content_hash"] == "deadbeef"
        assert record["coordinates_widened"] == {"scope": "org"}

    def test_empty_coordinates_widened_is_written_not_omitted(self) -> None:
        """`{}` is a meaningful value ("nothing widened"), distinct from
        `None` ("not a fold-into-existing record at all") — only `None`
        omits the key."""
        record = build_merge_provenance_record(
            merge_id="m1",
            write_kind="fold-into-existing",
            canonical_slug="canonical",
            source_paths=["old-a.md"],
            folded_sources=["old-a.md"],
            aliases_added=[],
            links_rewritten=[],
            canonical_content_hash="deadbeef",
            coordinates_widened={},
        )
        assert "coordinates_widened" in record
        assert record["coordinates_widened"] == {}
        assert "links_rewritten" in record
        assert record["links_rewritten"] == []

    def test_reader_tolerates_an_old_v1_record_missing_the_new_keys(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        record_merge_provenance(
            wiki,
            merge_id="legacy",
            write_kind="fold-into-existing",
            canonical_slug="canonical",
            source_paths=["old-a.md"],
        )
        ledger = wiki / "_merge_provenance.jsonl"
        text = ledger.read_text(encoding="utf-8")
        assert '"v":1' not in text.replace(" ", "")  # this write is v2
        # Hand-craft a genuine OLD v1 line (no fold-only keys at all) and
        # confirm the reader does not choke on it.
        import json

        ledger.write_text(
            json.dumps(
                {
                    "v": 1,
                    "ts": "2026-01-01T00:00:00Z",
                    "merge_id": "ancient",
                    "write_kind": "fold-into-existing",
                    "canonical_slug": "canonical",
                    "source_paths": ["old-a.md"],
                    "auto_applied": False,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        records = read_merge_provenance(wiki)
        assert len(records) == 1
        assert records[0]["v"] == 1
        assert "coordinates_widened" not in records[0]

    def test_record_merge_provenance_forwards_all_five_kwargs(
        self, tmp_path: Path
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        ok = record_merge_provenance(
            wiki,
            merge_id="m1",
            write_kind="fold-into-existing",
            canonical_slug="canonical",
            source_paths=["old-a.md"],
            folded_sources=["old-a.md"],
            aliases_added=["old-a"],
            links_rewritten=[
                {"path": "referrer.md", "from_slug": "old-a", "to_slug": "canonical"}
            ],
            canonical_content_hash="deadbeef",
            coordinates_widened={"valid-time": ["2025-01-01", "2026-12-31"]},
        )
        assert ok is True
        records = read_merge_provenance(wiki)
        assert len(records) == 1
        rec = records[0]
        assert rec["folded_sources"] == ["old-a.md"]
        assert rec["aliases_added"] == ["old-a"]
        assert rec["links_rewritten"][0]["from_slug"] == "old-a"
        assert rec["canonical_content_hash"] == "deadbeef"
        assert rec["coordinates_widened"] == {"valid-time": ["2025-01-01", "2026-12-31"]}
