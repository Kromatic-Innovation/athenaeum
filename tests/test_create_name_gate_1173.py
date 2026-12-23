# SPDX-License-Identifier: Apache-2.0
"""tier3_create / tier3_entity_from_text must not mint unusable entity names
(issue athenaeum#1173).

Before this fix, the create path applied no minimum specificity, no
common-word check, and no uniqueness check — it minted names like
"develop", "ready", "claim", "cwc", "yml" and bare issue refs ("#453") that
can never be useful as index keys. :func:`athenaeum.tiers.validate_create_name`
closes the two checks this issue owns (AC1 bare issue refs, AC2 short
all-lowercase tokens); :func:`athenaeum.tiers.gate_create_name_classifications`
wires that check into the SAME classification-time seam
:func:`athenaeum.tiers.partition_code_artifact_classifications` (athenaeum#680)
and :func:`athenaeum.tiers.resolve_address_named_classifications` (athenaeum#1126)
already use, at both transports, before any ``EntityAction`` is built.

One test class per rejection class (issue athenaeum#1173 AC6):

- ``TestValidateCreateName`` — the per-name checks in isolation: bare issue
  ref (AC1), short lowercase token (AC2), a legitimate short CAPITALIZED
  name that must still pass (pinning the AC5 false-positive surface), and
  an ordinary multi-token name unaffected.
- ``TestGateCreateNameClassifications`` — the list-level wiring: rejection,
  escalation, ``is_new=False`` (update) is never touched (scope guard —
  gates creation, not matching), and the athenaeum#1171-style proof that a
  bad sibling is skipped as a single action while a good sibling in the
  SAME call still survives.
- ``TestSyncTransportWiring`` — end to end through
  :func:`athenaeum.librarian.process_one`: an escalated name never becomes
  a page, its sibling create still lands, and the raw file's run completes
  normally (not wedged — no exception, no stuck-file retry). Also covers
  athenaeum#1170's create-path collision outcomes (disambiguate / escalate)
  through this same call.
- ``TestBatchTransportWiring`` — the athenaeum#1170 collision-disambiguation
  outcome through the OTHER transport, :func:`athenaeum.batch.process_batch_run`,
  proving the two call sites stay symmetric.
- ``TestFullRunDisambiguatesAcrossRuns`` — the same athenaeum#1170 disambiguation,
  end to end through TWO SEPARATE :func:`athenaeum.librarian.run` invocations
  (not a single ``process_one``/``process_batch_run`` call): a second run's
  Tier-2 classification proposing a name an earlier run already created
  must disambiguate, never mint a duplicate page.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from athenaeum.librarian import process_one
from athenaeum.models import (
    ClassifiedEntity,
    RawFile,
    TokenUsage,
    parse_frontmatter,
    render_frontmatter,
    stamp_tombstone,
)
from athenaeum.storage import load_entity_index
from athenaeum.tiers import (
    DEFAULT_CREATE_NAME_ESCALATE_MAX_CHARS,
    CreateNameCollisionError,
    CreateNameDemotedError,
    CreateNameEscalatedError,
    CreateNameRejectedError,
    _perform_oversize_log_demote,
    gate_create_name_classifications,
    resolve_create_name_escalate_max_chars,
    validate_create_name,
)

VALID_TYPES = ["person", "company", "concept", "reference"]
VALID_ACCESS = ["open", "internal", "confidential", "personal"]


def _classified(
    name: str,
    *,
    is_new: bool = True,
    observations: str = "",
    entity_type: str = "concept",
) -> ClassifiedEntity:
    return ClassifiedEntity(
        name=name,
        entity_type=entity_type,
        tags=[],
        access="internal",
        is_new=is_new,
        existing_uid=None if is_new else "existing-uid",
        observations=observations,
    )


def _raw(raw_dir: Path, content: str, filename: str = "note.md", *, content_reader) -> RawFile:
    raw_dir.mkdir(parents=True, exist_ok=True)
    path = raw_dir / filename
    path.write_text(content, encoding="utf-8")
    return RawFile(path=path, source=raw_dir.name, timestamp="", uuid8="", reader=content_reader)


def _write_page(
    wiki: Path,
    filename: str,
    *,
    uid: str,
    name: str,
    type_: str | None = None,
    aliases: list[str] | None = None,
    body: str = "Some content.\n",
) -> Path:
    """Write a minimal wiki page with frontmatter (issue athenaeum#1170 fixtures)."""
    wiki.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"uid: {uid}", f"name: {name}"]
    if type_ is not None:
        lines.append(f"type: {type_}")
    if aliases:
        lines.append("aliases:")
        lines.extend(f"  - {a}" for a in aliases)
    lines.append("---")
    lines.append("")
    lines.append(body)
    path = wiki / filename
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def _write_tombstone_page(
    wiki: Path,
    filename: str,
    *,
    uid: str,
    name: str,
    folded_into: str,
    type_: str | None = None,
    aliases: list[str] | None = None,
    body: str = "Some content.\n",
) -> Path:
    """Write a page already folded into *folded_into* (issue athenaeum#2527
    review follow-up), stamped via the real :func:`athenaeum.models.
    stamp_tombstone` — not a hand-written ``status: folded`` block — so the
    fixture carries exactly the three keys (``status``, ``folded_into``,
    ``embedded``) the real fold path writes."""
    wiki.mkdir(parents=True, exist_ok=True)
    meta: dict[str, object] = {"uid": uid, "name": name}
    if type_ is not None:
        meta["type"] = type_
    if aliases:
        meta["aliases"] = aliases
    meta = stamp_tombstone(meta, folded_into)
    path = wiki / filename
    path.write_text(render_frontmatter(meta) + "\n" + body, encoding="utf-8")
    return path


# ---------------------------------------------------------------------------
# validate_create_name — the single per-name validation point (AC3 seam)
# ---------------------------------------------------------------------------


class TestValidateCreateName:
    def test_bare_issue_ref_is_rejected(self) -> None:
        """AC1: `#453`-shaped names are refused unambiguously."""
        with pytest.raises(CreateNameRejectedError) as exc_info:
            validate_create_name("#453")
        assert exc_info.value.name == "#453"

    @pytest.mark.parametrize("name", ["#453", "#454", "#486"])
    def test_each_named_bare_ref_example_is_rejected(self, name: str) -> None:
        """The issue's own three named bare-ref mints all trip AC1."""
        with pytest.raises(CreateNameRejectedError):
            validate_create_name(name)

    def test_issue_ref_embedded_in_longer_text_is_not_rejected(self) -> None:
        """AC1 is anchored: a name that merely CONTAINS a ref is untouched."""
        validate_create_name("Fix #453 crash")  # must not raise

    @pytest.mark.parametrize("name", ["develop", "ready", "claim", "cwc", "yml"])
    def test_each_named_short_lowercase_example_is_escalated(self, name: str) -> None:
        """AC2: every one of the issue's five named short-lowercase mints
        escalates, never silently mints."""
        with pytest.raises(CreateNameEscalatedError) as exc_info:
            validate_create_name(name)
        assert exc_info.value.name == name

    def test_legitimate_short_capitalized_name_passes(self) -> None:
        """AC5 false-positive pin: a real short, capitalized org name
        (picked from the issue's own "do not ban" list) must NOT be
        escalated or rejected — the guard is shape/case-based, not a
        dictionary check."""
        validate_create_name("Ford")  # must not raise

    def test_ordinary_multi_token_name_is_unaffected(self) -> None:
        """A normal multi-word entity name is exempt outright (whitespace
        alone disqualifies both AC1 and AC2)."""
        validate_create_name("Alice Zhang")  # must not raise

    def test_boundary_is_inclusive_of_seven_chars(self) -> None:
        """DEFAULT_CREATE_NAME_ESCALATE_MAX_CHARS must be 7 (inclusive) so
        the issue's own longest named example, "develop" (7 chars), is
        actually covered by the shipped default."""
        assert DEFAULT_CREATE_NAME_ESCALATE_MAX_CHARS == 7
        assert resolve_create_name_escalate_max_chars(None) == 7
        with pytest.raises(CreateNameEscalatedError):
            validate_create_name("develop")  # exactly 7 chars
        validate_create_name("develops")  # 8 chars: must not raise

    def test_uppercase_short_token_is_never_escalated(self) -> None:
        """A short but NON-lowercase token (an acronym, say) is exempt —
        AC2 is a case-sensitive shape check, never a word-list lookup."""
        validate_create_name("CWC")  # must not raise

    def test_short_alnum_with_no_letters_is_not_escalated(self) -> None:
        """A short token with no alphabetic character at all (e.g. a bare
        number) is not the "generic word" shape AC2 targets."""
        validate_create_name("123")  # must not raise

    def test_no_dictionary_word_list_is_consulted(self) -> None:
        """AC5 regression guard, made explicit: common short dictionary
        words that are legitimate real entities in the issue's own
        accounting must all survive when capitalized — proving the check
        is shape-only, not a word-list membership test."""
        for name in ("Amazon", "Ford", "Gap", "Box", "Docker", "Oracle"):
            validate_create_name(name)  # must not raise for any of these


# ---------------------------------------------------------------------------
# validate_create_name — uniqueness check (issue athenaeum#1170, AC1)
# ---------------------------------------------------------------------------


class TestValidateCreateNameUniqueness:
    def test_no_index_supplied_skips_the_check_entirely(self) -> None:
        """Byte-identical-behavior guard: with `index=None` (every
        pre-athenaeum#1170 caller), a name that WOULD collide if an index were
        supplied must still pass, since the check never runs."""
        validate_create_name("WidgetCo")  # must not raise — no index given

    def test_no_collision_passes(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        index = load_entity_index(wiki, reader=content_reader)
        validate_create_name("WidgetCo", index=index, entity_type="company")

    def test_same_type_collision_raises(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError) as exc_info:
            validate_create_name("Acme", index=index, entity_type="company")
        assert exc_info.value.existing_uid == "u1"
        assert exc_info.value.existing_type == "company"

    def test_alias_collision_raises(self, tmp_path: Path, content_reader) -> None:
        """An alias hit is a genuine reachability collision, same as a
        primary-name hit."""
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "acme.md", uid="u1", name="Acme Corp", type_="company",
            aliases=["Acme"],
        )
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError):
            validate_create_name("Acme", index=index, entity_type="company")

    def test_unknown_existing_type_still_raises_with_none_type(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme")  # no type: at all
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError) as exc_info:
            validate_create_name("Acme", index=index, entity_type="company")
        assert exc_info.value.existing_type is None

    def test_different_type_is_allowed_through_unchanged(
        self, tmp_path: Path, content_reader
    ) -> None:
        """The operator's worked example: a `type: project` repo and a
        `type: person` sharing a name must NOT collide."""
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "tristankromer-project.md", uid="u1",
            name="tristankromer", type_="project",
        )
        index = load_entity_index(wiki, reader=content_reader)
        validate_create_name("tristankromer", index=index, entity_type="person")

    def test_type_comparison_is_case_insensitive_and_stripped(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="Company")
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError):
            validate_create_name("Acme", index=index, entity_type=" company ")

    def test_no_entity_type_declared_treats_as_same_type_collision(
        self, tmp_path: Path, content_reader
    ) -> None:
        """`entity_type` falsy (e.g. an update-only classification's default
        `""`) never triggers the different-type exemption — collision still
        raises."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError):
            validate_create_name("Acme", index=index, entity_type=None)


# ---------------------------------------------------------------------------
# gate_create_name_classifications — the list-level wiring (both transports)
# ---------------------------------------------------------------------------


class TestGateCreateNameClassifications:
    def test_bare_issue_ref_dropped_and_recorded_rejected(self) -> None:
        outcome = gate_create_name_classifications(
            [_classified("#453")], "raw/ref.md", "Some text citing #453."
        )
        assert outcome.kept == []
        assert outcome.rejected == ("#453",)
        assert outcome.escalations == ()

    def test_short_lowercase_name_dropped_and_escalated(self) -> None:
        outcome = gate_create_name_classifications(
            [_classified("develop")], "raw/ref.md", "Something about develop happened."
        )
        assert outcome.kept == []
        assert outcome.rejected == ()
        assert len(outcome.escalations) == 1
        item = outcome.escalations[0]
        assert item.raw_ref == "raw/ref.md"
        assert item.entity_name == "develop"
        assert item.conflict_type == "short_name_escalated"
        assert "develop" in item.description
        assert "Something about develop happened." in item.description

    def test_update_classification_is_never_gated(self) -> None:
        """Scope guard: an is_new=False classification names an EXISTING
        page this file is about to merge into — gating it would be gating
        MATCHING, not creation, which this issue puts explicitly out of
        scope. A name that WOULD trip both AC1 and AC2 must still pass
        through completely unchanged when is_new=False."""
        c = _classified("develop", is_new=False)
        outcome = gate_create_name_classifications([c], "raw/ref.md", "")
        assert outcome.kept == [c]
        assert outcome.rejected == ()
        assert outcome.escalations == ()

    def test_legitimate_short_name_kept_unchanged(self) -> None:
        c = _classified("Ford")
        outcome = gate_create_name_classifications([c], "raw/ref.md", "")
        assert outcome.kept == [c]

    def test_ordinary_multi_token_name_kept_unchanged(self) -> None:
        c = _classified("Alice Zhang")
        outcome = gate_create_name_classifications([c], "raw/ref.md", "")
        assert outcome.kept == [c]

    def test_bad_sibling_skipped_good_sibling_still_lands(self) -> None:
        """athenaeum#1171-pattern proof: rejecting/escalating one
        classification in a raw file's batch must be scoped to THAT
        classification, never the whole file. Two creates for the SAME
        raw file — one bare-issue-ref junk, one ordinary — only the junk
        one is dropped."""
        good = _classified("WidgetGood", observations="Facts about WidgetGood.")
        bad = _classified("#453", observations="Citing #453.")
        outcome = gate_create_name_classifications(
            [bad, good], "raw/ref.md", "Citing #453. Facts about WidgetGood."
        )
        assert outcome.kept == [good]
        assert outcome.rejected == ("#453",)
        assert outcome.escalations == ()

    def test_mixed_rejected_and_escalated_siblings(self) -> None:
        good = _classified("WidgetGood")
        bad_rejected = _classified("#453")
        bad_escalated = _classified("ready")
        outcome = gate_create_name_classifications(
            [bad_rejected, bad_escalated, good], "raw/ref.md", "text"
        )
        assert outcome.kept == [good]
        assert outcome.rejected == ("#453",)
        assert len(outcome.escalations) == 1
        assert outcome.escalations[0].entity_name == "ready"


# ---------------------------------------------------------------------------
# gate_create_name_classifications — uniqueness wiring (issue athenaeum#1170, AC1)
# ---------------------------------------------------------------------------


class TestGateCreateNameClassificationsCollision:
    def test_same_type_collision_is_disambiguated_to_an_update(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        index = load_entity_index(wiki, reader=content_reader)
        c = _classified("Acme", entity_type="company", observations="New fact.")
        outcome = gate_create_name_classifications(
            [c], "raw/ref.md", "New fact.", index=index
        )
        assert outcome.rejected == ()
        assert outcome.escalations == ()
        assert outcome.disambiguated == ("Acme",)
        assert len(outcome.kept) == 1
        kept = outcome.kept[0]
        assert kept.is_new is False
        assert kept.existing_uid == "u1"
        assert kept.name == "Acme"
        assert kept.observations == "New fact."

    def test_unknown_type_collision_is_escalated_not_disambiguated(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme")  # no type:
        index = load_entity_index(wiki, reader=content_reader)
        c = _classified("Acme", entity_type="company", observations="New fact.")
        outcome = gate_create_name_classifications(
            [c], "raw/ref.md", "New fact.", index=index
        )
        assert outcome.kept == []
        assert outcome.rejected == ()
        assert outcome.disambiguated == ()
        assert len(outcome.escalations) == 1
        item = outcome.escalations[0]
        assert item.entity_name == "Acme"
        assert item.conflict_type == "name_collision"
        assert "New fact." in item.description

    def test_different_type_collision_is_allowed_through_unchanged(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki, "tristankromer-project.md", uid="u1",
            name="tristankromer", type_="project",
        )
        index = load_entity_index(wiki, reader=content_reader)
        c = _classified("tristankromer", entity_type="person")
        outcome = gate_create_name_classifications([c], "raw/ref.md", "", index=index)
        assert outcome.kept == [c]
        assert outcome.rejected == ()
        assert outcome.escalations == ()
        assert outcome.disambiguated == ()

    def test_no_collision_kept_unchanged(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        index = load_entity_index(wiki, reader=content_reader)
        c = _classified("WidgetCo", entity_type="company")
        outcome = gate_create_name_classifications([c], "raw/ref.md", "", index=index)
        assert outcome.kept == [c]
        assert outcome.disambiguated == ()

    def test_no_index_supplied_is_byte_identical(self, tmp_path: Path) -> None:
        """Default `index=None`: the athenaeum#1173-era call shape is unaffected
        even for a name that WOULD collide if an index were supplied."""
        c = _classified("Acme", entity_type="company")
        outcome = gate_create_name_classifications([c], "raw/ref.md", "")
        assert outcome.kept == [c]
        assert outcome.disambiguated == ()


# ---------------------------------------------------------------------------
# validate_create_name / gate_create_name_classifications — alias-aware
# short-name collision check (issue athenaeum#2527)
# ---------------------------------------------------------------------------


class TestValidateCreateNameShortNameAliasAware:
    """AC1-AC4 at the `validate_create_name` layer: a short single-token
    name is resolved against the index's name/alias pool BEFORE the
    athenaeum#1173 escalation fires."""

    def test_no_match_escalates_with_the_same_reason_as_before(
        self, tmp_path: Path, content_reader
    ) -> None:
        """AC2, "no behaviour change": with an index supplied but no page
        answering to the token, `reason` must be byte-identical to the
        pre-athenaeum#2527 string — not merely "still escalates"."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme Corp", type_="company")
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameEscalatedError) as exc_info:
            validate_create_name("develop", index=index)
        assert exc_info.value.reason == "short single lowercase token (<= 7 chars)"

    def test_single_name_match_raises_collision_not_escalation(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Exactly one page's `name:` normalizes to the token: a
        CreateNameCollisionError, never CreateNameEscalatedError, so the
        gate's existing fold machinery attaches instead of escalating."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "cwc.md", uid="u1", name="cwc", type_="concept")
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError) as exc_info:
            validate_create_name("cwc", index=index, entity_type="concept")
        assert exc_info.value.existing_uid == "u1"
        assert exc_info.value.existing_type == "concept"

    def test_single_alias_match_raises_collision_not_escalation(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Same, but the token only matches via `aliases:`, not the page's
        own `name:` — the AC's headline scenario (a renamed page keeping
        its old short name reachable)."""
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "cwc-platform.md",
            uid="u1",
            name="CWC Platform",
            type_="concept",
            aliases=["cwc"],
        )
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError) as exc_info:
            validate_create_name("cwc", index=index, entity_type="concept")
        assert exc_info.value.existing_uid == "u1"

    def test_alias_from_the_real_athenaeum_2488_rename_command_matches(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """AC4: the alias must come from the REAL rename primitive
        (:mod:`athenaeum.entity_rename`, issue athenaeum#2488's rename
        command), not a hand-written `aliases:` list — proving this guard
        resolves the actual shape that command produces, not an assumed
        one."""
        from athenaeum.entity_rename import apply_rename, build_rename_preview
        wiki = tmp_path / "wiki"
        _write_page(wiki, "develop.md", uid="u1", name="develop", type_="concept")
        store = open_test_store(tmp_path)
        preview = build_rename_preview(store, "u1", "Development Branch Policy")
        assert preview.error is None
        apply_rename(store, preview, by="tristan", reason="athenaeum#2527 fixture")

        # The rename primitive appended the old short name to aliases: —
        # confirm the fixture actually exercises that shape before relying
        # on it.
        meta, _ = parse_frontmatter(
            (wiki / "develop.md").read_text(encoding="utf-8")
        )
        assert meta["aliases"] == ["develop"]

        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError) as exc_info:
            validate_create_name("develop", index=index, entity_type="concept")
        assert exc_info.value.existing_uid == "u1"

    def test_two_matches_escalate_naming_both_candidates(
        self, tmp_path: Path, content_reader
    ) -> None:
        """AC3: 2+ matches still escalate (never silently pick one), and the
        candidate pages are named in `reason` (which the gate's
        EscalationItem.description already carries verbatim)."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "yml-one.md", uid="u1", name="yml", type_="concept")
        _write_page(
            wiki,
            "yml-two.md",
            uid="u2",
            name="YAML Config Format",
            type_="concept",
            aliases=["yml"],
        )
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameEscalatedError) as exc_info:
            validate_create_name("yml", index=index, entity_type="concept")
        reason = exc_info.value.reason
        assert "u1" in reason
        assert "u2" in reason
        assert "yml" in reason
        assert "YAML Config Format" in reason

    def test_different_type_candidate_is_not_counted_as_a_match(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Same type-scoping exemption the athenaeum#1170 uniqueness check
        already applies: a differently-typed page sharing the token is
        legitimate name reuse, not a match — so with the ONE real match
        left, this still resolves to a collision, not an escalation."""
        wiki = tmp_path / "wiki"
        _write_page(wiki, "ford-person.md", uid="person-1", name="Ford", type_="person")
        _write_page(wiki, "ford-co.md", uid="co-1", name="ford", type_="company")
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError) as exc_info:
            validate_create_name("ford", index=index, entity_type="company")
        assert exc_info.value.existing_uid == "co-1"

    def test_tombstone_only_match_still_escalates(self, tmp_path: Path, content_reader) -> None:
        """Review follow-up (issue athenaeum#2527): a page already folded
        away keeps its pre-fold `name:`/`aliases:` on disk but no longer
        answers to them — its fold target does. Before this issue a short
        token that only hit a tombstone always escalated (the old code
        never consulted the index at all); this must still escalate, not
        fold the new observation onto a dead page's uid."""
        wiki = tmp_path / "wiki"
        _write_tombstone_page(
            wiki,
            "cwc-ghost.md",
            uid="ghost-1",
            name="cwc",
            folded_into="cwc-platform",
            type_="concept",
        )
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameEscalatedError) as exc_info:
            validate_create_name("cwc", index=index, entity_type="concept")
        assert exc_info.value.reason == "short single lowercase token (<= 7 chars)"

    def test_tombstone_plus_one_live_match_is_treated_as_the_single_match(
        self, tmp_path: Path, content_reader
    ) -> None:
        """A tombstone sharing the token alongside exactly one LIVE page
        must not inflate the count to 2+ — it is excluded entirely, so
        this still resolves as a single-match collision."""
        wiki = tmp_path / "wiki"
        _write_tombstone_page(
            wiki,
            "cwc-ghost.md",
            uid="ghost-1",
            name="cwc",
            folded_into="cwc-platform",
            type_="concept",
        )
        _write_page(
            wiki,
            "cwc-platform.md",
            uid="live-1",
            name="CWC Platform",
            type_="concept",
            aliases=["cwc"],
        )
        index = load_entity_index(wiki, reader=content_reader)
        with pytest.raises(CreateNameCollisionError) as exc_info:
            validate_create_name("cwc", index=index, entity_type="concept")
        assert exc_info.value.existing_uid == "live-1"

    def test_no_index_supplied_is_byte_identical(self) -> None:
        """Default `index=None`: every pre-athenaeum#2527 caller that does
        not pass an index is unaffected — the match check never runs."""
        with pytest.raises(CreateNameEscalatedError) as exc_info:
            validate_create_name("cwc")
        assert exc_info.value.reason == "short single lowercase token (<= 7 chars)"


class TestGateCreateNameClassificationsShortNameAliasAware:
    """AC1-AC3 at the `gate_create_name_classifications` layer: the
    three-way outcome actually reaches `CreateNameGateOutcome`."""

    def test_single_match_attaches_no_escalation_item(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_page(
            wiki,
            "cwc-platform.md",
            uid="u1",
            name="CWC Platform",
            type_="concept",
            aliases=["cwc"],
        )
        index = load_entity_index(wiki, reader=content_reader)
        c = _classified("cwc", entity_type="concept", observations="Mentioned cwc again.")
        outcome = gate_create_name_classifications(
            [c], "raw/ref.md", "Mentioned cwc again.", index=index
        )
        assert outcome.escalations == ()
        assert outcome.rejected == ()
        assert outcome.disambiguated == ("cwc",)
        assert len(outcome.kept) == 1
        kept = outcome.kept[0]
        assert kept.is_new is False
        assert kept.existing_uid == "u1"
        assert kept.observations == "Mentioned cwc again."

    def test_no_match_escalates_short_name_escalated_as_before(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme Corp", type_="company")
        index = load_entity_index(wiki, reader=content_reader)
        c = _classified("develop")
        outcome = gate_create_name_classifications(
            [c], "raw/ref.md", "Something about develop happened.", index=index
        )
        assert outcome.kept == []
        assert outcome.rejected == ()
        assert len(outcome.escalations) == 1
        item = outcome.escalations[0]
        assert item.conflict_type == "short_name_escalated"
        assert "develop" in item.description
        assert "Something about develop happened." in item.description

    def test_two_matches_escalate_short_name_escalated_naming_candidates(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_page(wiki, "yml-one.md", uid="u1", name="yml", type_="concept")
        _write_page(
            wiki,
            "yml-two.md",
            uid="u2",
            name="YAML Config Format",
            type_="concept",
            aliases=["yml"],
        )
        index = load_entity_index(wiki, reader=content_reader)
        c = _classified("yml", entity_type="concept")
        outcome = gate_create_name_classifications([c], "raw/ref.md", "", index=index)
        assert outcome.kept == []
        assert outcome.disambiguated == ()
        assert len(outcome.escalations) == 1
        item = outcome.escalations[0]
        assert item.conflict_type == "short_name_escalated"
        assert "u1" in item.description
        assert "u2" in item.description
        assert "YAML Config Format" in item.description


# ---------------------------------------------------------------------------
# Sync-transport wiring — athenaeum.librarian.process_one
# ---------------------------------------------------------------------------


class TestSyncTransportWiring:
    def test_escalated_name_never_becomes_a_page_sibling_still_created(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        raw = _raw(
            knowledge / "raw" / "producer",
            "Also file this under develop. WidgetGood shipped today.\n",
            content_reader=content_reader,
        )

        def _fake_tier2_classify(*_args: object, **_kwargs: object) -> list[ClassifiedEntity]:
            return [
                _classified("develop", observations="Also file this under develop."),
                _classified("WidgetGood", observations="WidgetGood shipped today."),
            ]

        monkeypatch.setattr("athenaeum.librarian.tier2_classify", _fake_tier2_classify)

        classify_client = MagicMock()
        classify_client.messages.create.side_effect = AssertionError(
            "tier2_classify is monkeypatched — the real classify client must never be called"
        )

        write_response = MagicMock()
        write_response.content = [
            MagicMock(text="# WidgetGood\n\nShipped today.[^1]\n\n[^1]: producer/note.md")
        ]
        write_client = MagicMock()
        write_client.messages.create.return_value = write_response

        usage = TokenUsage()
        result = process_one(
            raw,
            load_entity_index(wiki, reader=content_reader),
            wiki,
            classify_client,
            valid_types=VALID_TYPES,
            valid_tags=[],
            valid_access=VALID_ACCESS,
            usage=usage,
            write_client=write_client,
        )

        # The raw file's run completed normally — no exception, i.e. not
        # wedged into a stuck-file retry loop.
        assert [e.name for e in result.created] == ["WidgetGood"]
        assert len(result.escalated) == 1
        assert result.escalated[0].entity_name == "develop"

        # No page named/keyed "develop" was ever written.
        page_names = sorted(p.stem for p in wiki.glob("*.md") if not p.name.startswith("_"))
        assert len(page_names) == 1
        assert page_names[0].endswith("widgetgood")
        assert not any("develop" in n for n in page_names)

        pending = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        assert "develop" in pending
        assert "Also file this under develop." in pending

        # tier3_create was only ever called once (for the surviving sibling).
        assert write_client.messages.create.call_count == 1

    def test_rejected_bare_ref_name_never_becomes_a_page(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        raw = _raw(
            knowledge / "raw" / "producer",
            "Citing #453 with no other subject.\n",
            content_reader=content_reader,
        )

        def _fake_tier2_classify(*_args: object, **_kwargs: object) -> list[ClassifiedEntity]:
            return [_classified("#453", observations="Citing #453 with no other subject.")]

        monkeypatch.setattr("athenaeum.librarian.tier2_classify", _fake_tier2_classify)

        classify_client = MagicMock()
        classify_client.messages.create.side_effect = AssertionError(
            "tier2_classify is monkeypatched — the real classify client must never be called"
        )
        write_client = MagicMock()
        write_client.messages.create.side_effect = AssertionError(
            "No actions survive the name gate here — tier-3 must never be called"
        )

        result = process_one(
            raw,
            load_entity_index(wiki, reader=content_reader),
            wiki,
            classify_client,
            valid_types=VALID_TYPES,
            valid_tags=[],
            valid_access=VALID_ACCESS,
            write_client=write_client,
        )

        assert result.created == []
        # Rejected (not escalated): no pending-question entry, no page.
        assert result.escalated == []
        assert list(wiki.glob("*.md")) == []

    def test_colliding_create_disambiguates_to_an_update_no_new_page(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC1 end-to-end (issue athenaeum#1170): a create for a name that
        already indexes to a SAME-TYPE existing page must be rewritten to an
        update against that page's uid, never mint a second, colliding page."""
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme", type_="company")
        raw = _raw(
            knowledge / "raw" / "producer",
            "Acme announced a new product line today.\n",
            content_reader=content_reader,
        )

        def _fake_tier2_classify(*_args: object, **_kwargs: object) -> list[ClassifiedEntity]:
            return [
                _classified(
                    "Acme",
                    entity_type="company",
                    observations="Acme announced a new product line today.",
                )
            ]

        monkeypatch.setattr("athenaeum.librarian.tier2_classify", _fake_tier2_classify)

        def _fake_tier3_merge(action, existing_body, source_ref, client, **_kwargs):
            return existing_body + "\n\nNew product line announced.\n", None

        monkeypatch.setattr("athenaeum.tiers.tier3_merge", _fake_tier3_merge)

        classify_client = MagicMock()
        classify_client.messages.create.side_effect = AssertionError(
            "tier2_classify is monkeypatched — the real classify client must never be called"
        )
        write_client = MagicMock()
        write_client.messages.create.side_effect = AssertionError(
            "tier3_merge is monkeypatched — the real write client must never be called"
        )

        result = process_one(
            raw,
            load_entity_index(wiki, reader=content_reader),
            wiki,
            classify_client,
            valid_types=VALID_TYPES,
            valid_tags=[],
            valid_access=VALID_ACCESS,
            write_client=write_client,
        )

        # No new page was minted — still exactly the one pre-existing page.
        page_names = sorted(p.stem for p in wiki.glob("*.md") if not p.name.startswith("_"))
        assert page_names == ["acme"]
        assert result.created == []
        assert result.updated == ["u1"]
        assert result.escalated == []
        assert "New product line announced." in (wiki / "acme.md").read_text(encoding="utf-8")

    def test_unknown_type_collision_escalates_no_page_created(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        """AC1 end-to-end: a create colliding with an existing page whose
        type cannot be confirmed is escalated, not silently folded in and
        not minted as a duplicate."""
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        _write_page(wiki, "acme.md", uid="u1", name="Acme")  # no type: at all
        raw = _raw(
            knowledge / "raw" / "producer",
            "Acme announced a new product line today.\n",
            content_reader=content_reader,
        )

        def _fake_tier2_classify(*_args: object, **_kwargs: object) -> list[ClassifiedEntity]:
            return [
                _classified(
                    "Acme",
                    entity_type="company",
                    observations="Acme announced a new product line today.",
                )
            ]

        monkeypatch.setattr("athenaeum.librarian.tier2_classify", _fake_tier2_classify)

        classify_client = MagicMock()
        classify_client.messages.create.side_effect = AssertionError(
            "tier2_classify is monkeypatched — the real classify client must never be called"
        )
        write_client = MagicMock()
        write_client.messages.create.side_effect = AssertionError(
            "No actions survive the name gate here — tier-3 must never be called"
        )

        result = process_one(
            raw,
            load_entity_index(wiki, reader=content_reader),
            wiki,
            classify_client,
            valid_types=VALID_TYPES,
            valid_tags=[],
            valid_access=VALID_ACCESS,
            write_client=write_client,
        )

        assert result.created == []
        assert result.updated == []
        assert len(result.escalated) == 1
        assert result.escalated[0].entity_name == "Acme"
        assert result.escalated[0].conflict_type == "name_collision"

        page_names = sorted(p.stem for p in wiki.glob("*.md") if not p.name.startswith("_"))
        assert page_names == ["acme"]  # unchanged, byte-for-byte
        pending = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        assert "Acme" in pending


# ---------------------------------------------------------------------------
# Batch-transport wiring — athenaeum.batch.process_batch_run (issue athenaeum#1170
# code review "nit": the sync transport (TestSyncTransportWiring above) had a
# collision end-to-end test; the batch transport's symmetric `index=index`
# wiring (see batch.py's own "same call as the sync transport" comment) did
# not. One minimal test, mirroring the sync one, so the two call sites stay
# provably symmetric rather than merely commented as such.
# ---------------------------------------------------------------------------


class TestBatchTransportWiring:
    def test_colliding_create_disambiguates_to_an_update_no_new_page(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader, open_test_store
    ) -> None:
        from athenaeum.batch import process_batch_run

        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        (wiki / "acme1234-acme-corp.md").write_text(
            "---\nuid: acme1234\nname: Acme\ntype: company\n---\n\nAcme is a company.\n",
            encoding="utf-8",
        )
        raw = _raw(
            knowledge / "raw" / "producer",
            "Acme announced a new product line today.\n",
            content_reader=content_reader,
        )

        def _fake_tier2_classify(*_args: object, **_kwargs: object) -> list[ClassifiedEntity]:
            return [
                _classified(
                    "Acme",
                    entity_type="company",
                    observations="Acme announced a new product line today.",
                )
            ]

        monkeypatch.setattr("athenaeum.batch.tier2_classify", _fake_tier2_classify)

        def _fake_tier3_merge(action, existing_body, source_ref, client, **_kwargs):
            return existing_body + "\n\nNew product line announced.\n", None

        monkeypatch.setattr("athenaeum.batch.tier3_merge", _fake_tier3_merge)

        classify_client = MagicMock()
        classify_client.messages.create.side_effect = AssertionError(
            "tier2_classify is monkeypatched — the real classify client must never be called"
        )
        write_client = MagicMock()
        write_client.messages.create.side_effect = AssertionError(
            "tier3_merge is monkeypatched — the real write client must never be called"
        )

        result = process_batch_run(
            [raw],
            load_entity_index(wiki, reader=content_reader),
            open_test_store.for_directory(wiki).store,
            classify_client,
            valid_types=VALID_TYPES,
            valid_tags=[],
            valid_access=VALID_ACCESS,
            usage=TokenUsage(),
            config=None,
            max_api_calls=100,
            write_client=write_client,
            batch_classify=False,
            batch_write=False,
        )

        # No new page was minted -- still exactly the one pre-existing page --
        # same "disambiguate, don't duplicate" outcome as the sync transport.
        page_names = sorted(p.stem for p in wiki.glob("*.md") if not p.name.startswith("_"))
        assert page_names == ["acme1234-acme-corp"]
        assert result.created == 0
        assert result.updated == 1
        assert result.escalated == 0
        assert "New product line announced." in (
            wiki / "acme1234-acme-corp.md"
        ).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Config idiom (librarian.create_name_escalate_max_chars)
# ---------------------------------------------------------------------------


class TestResolveCreateNameEscalateMaxChars:
    def test_default_is_seven(self) -> None:
        assert resolve_create_name_escalate_max_chars(None) == 7

    def test_configured_value_is_honored(self) -> None:
        config = {"librarian": {"create_name_escalate_max_chars": 4}}
        assert resolve_create_name_escalate_max_chars(config) == 4
        # "cwc" (3 chars) still escalates under a tighter configured bound...
        with pytest.raises(CreateNameEscalatedError):
            validate_create_name("cwc", config)
        # ...but "ready" (5 chars) no longer does, since 5 > the configured 4.
        validate_create_name("ready", config)

    def test_bool_is_rejected_like_every_other_librarian_int_knob(self) -> None:
        config = {"librarian": {"create_name_escalate_max_chars": True}}
        assert resolve_create_name_escalate_max_chars(config) == 7

    def test_non_positive_value_falls_back_to_default(self) -> None:
        config = {"librarian": {"create_name_escalate_max_chars": 0}}
        assert resolve_create_name_escalate_max_chars(config) == 7


# ---------------------------------------------------------------------------
# Full librarian.run() coverage: disambiguation across TWO SEPARATE runs
# (issue athenaeum#1170 code review, item 5). TestSyncTransportWiring /
# TestBatchTransportWiring above prove disambiguation within a single
# process_one / process_batch_run call; this proves the same behavior
# end-to-end through the real run() orchestration across two independent
# invocations — the shape that actually surfaces in production (a nightly
# run re-classifying a name a PRIOR night's run already minted). This exact
# interaction was found missing coverage when it surfaced, entangled with
# an unrelated wall-clock bound, in
# tests/test_librarian_quarantine.py::test_wall_clock_bound_full_cycle_to_quarantine_and_release
# (PR athenaeum#1249 code review) — this test isolates the SAME behavior
# without that bound's machinery.
# ---------------------------------------------------------------------------


class TestFullRunDisambiguatesAcrossRuns:
    def test_second_run_over_already_created_entity_disambiguates(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, open_test_store
    ) -> None:
        import json
        import subprocess

        import anthropic as anthropic_mod

        from athenaeum.librarian import run

        root = tmp_path / "knowledge"
        wiki = root / "wiki"
        wiki.mkdir(parents=True)
        sessions = root / "raw" / "sessions"
        sessions.mkdir(parents=True)
        (sessions / ".gitkeep").write_text("")
        subprocess.run(["git", "init", "-q", "-b", "test-branch"], cwd=root, check=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"], cwd=root, check=True
        )
        subprocess.run(["git", "config", "user.name", "Test Runner"], cwd=root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)
        store = open_test_store(root)

        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        monkeypatch.delenv("ATHENAEUM_MAX_API_CALLS", raising=False)

        classify_response = MagicMock()
        classify_response.content = [
            MagicMock(
                text=json.dumps(
                    [
                        {
                            "name": "Acme",
                            "entity_type": "company",
                            "tags": [],
                            "access": "internal",
                            "observations": "A fact about Acme.",
                        }
                    ]
                )
            )
        ]
        create_response = MagicMock()
        create_response.content = [MagicMock(text="# Acme\n\nA fact about Acme.\n")]
        # Run 2's merge is a valid anchored-ops patch response (unlike the
        # wall-clock test's fallback-forcing fixture) -- a single call
        # suffices, since disambiguation this time does not need to be
        # entangled with the patch-then-fallback mechanic.
        merge_response = MagicMock()
        merge_response.content = [
            MagicMock(
                text=json.dumps(
                    {"ops": [{"op": "append_section", "text": "A second fact about Acme."}]}
                )
            )
        ]

        run_number = {"n": 0}

        def _fake_anthropic(**_kwargs: object) -> MagicMock:
            run_number["n"] += 1
            responses = iter(
                [classify_response, create_response]
                if run_number["n"] == 1
                else [classify_response, merge_response]
            )
            client = MagicMock()
            client.messages.create.side_effect = lambda **p: next(responses)
            return client

        monkeypatch.setattr(anthropic_mod, "Anthropic", _fake_anthropic)

        # Run 1: Tier-2 (mocked) proposes "Acme" -- no existing page, so it
        # creates one. Raw content deliberately avoids the literal string
        # "Acme" so Tier-1's programmatic index-key match never independently
        # fires -- only the mocked Tier-2 classification drives this.
        (sessions / "20240101T000000Z-aaaaaaa1.md").write_text(
            "A note about widgets.\n", encoding="utf-8"
        )
        run(
            raw_store=store,
            wiki_store=store,
            store=store,
            max_api_calls=100,
            max_runtime=0,
        )

        pages_after_run1 = sorted(
            p for p in wiki.glob("*.md") if not p.name.startswith("_")
        )
        assert len(pages_after_run1) == 1
        assert pages_after_run1[0].name.endswith("acme.md")

        # Run 2: a second, unrelated raw file. Tier-1 still has no reason to
        # match it (its text mentions widgets, not "Acme"), but the mocked
        # Tier-2 classify response ALWAYS proposes "Acme" again, is_new=True
        # -- simulating exactly the shape that, pre-athenaeum#1170, minted a
        # colliding duplicate page. The athenaeum#1170 create-path gate must
        # disambiguate this into an update against run 1's page instead.
        (sessions / "20240102T000000Z-aaaaaaa2.md").write_text(
            "Another note about widgets.\n", encoding="utf-8"
        )
        run(
            raw_store=store,
            wiki_store=store,
            store=store,
            max_api_calls=100,
            max_runtime=0,
        )

        pages_after_run2 = sorted(
            p for p in wiki.glob("*.md") if not p.name.startswith("_")
        )
        # Still exactly ONE page -- no duplicate "Acme" page was minted --
        # and it is the SAME file run 1 created, now carrying run 2's merge.
        assert len(pages_after_run2) == 1
        assert pages_after_run2[0] == pages_after_run1[0]
        assert "A second fact about Acme." in pages_after_run2[0].read_text(
            encoding="utf-8"
        )


# ---------------------------------------------------------------------------
# Issue athenaeum#1406: a log-demoted page's name must not be re-mintable --
# validate_create_name()/gate_create_name_classifications()'s half of the
# guard. tests/test_page_size_gate.py::TestLogDemoteRetiredNameGuard covers
# the record _perform_oversize_log_demote() writes; this covers what a
# subsequent create attempt does with it.
# ---------------------------------------------------------------------------


def _demoted_wiki(
    tmp_path: Path,
    store: object,
    *,
    uid: str = "aaaa1111",
    name: str = "dijkstra",
    aliases: list[str] | None = None,
) -> Path:
    wiki = tmp_path / "wiki"
    target = _write_page(wiki, f"{uid}.md", uid=uid, name=name, type_="person", aliases=aliases)
    config = {"librarian": {"preserved_log_dir": "logs"}}
    dest = _perform_oversize_log_demote(target, store, config)
    assert dest is not None
    return wiki


class TestValidateCreateNameRetiredGuard:
    def test_demoted_name_is_refused(self, tmp_path: Path, content_reader, open_test_store) -> None:
        wiki = _demoted_wiki(tmp_path, open_test_store(tmp_path))
        index = load_entity_index(wiki, reader=content_reader)

        with pytest.raises(CreateNameDemotedError) as exc_info:
            validate_create_name("dijkstra", index=index, entity_type="person")

        assert exc_info.value.existing_uid == "aaaa1111"
        assert "logs" in exc_info.value.demoted_to

    def test_demoted_alias_is_also_refused(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        wiki = _demoted_wiki(
            tmp_path, open_test_store(tmp_path), aliases=["Dijkstra the Developer"]
        )
        index = load_entity_index(wiki, reader=content_reader)

        with pytest.raises(CreateNameDemotedError):
            validate_create_name(
                "Dijkstra the Developer", index=index, entity_type="person"
            )

    def test_an_index_whose_wiki_the_seam_refuses_degrades_to_no_retired_names(
        self,
    ) -> None:
        """Fail-open (athenaeum#3919): an index with no store whose wiki folder the store
        seam cannot resolve (a ``TypeError``) means no retired names, as it did while
        ``_load_retired_names`` resolved the path inside its own ``try``. It must not
        raise out of the create gate."""
        index = MagicMock()
        index.store = None  # built from a bare folder
        index.wiki_directory.return_value = object()  # not a path: resolve_store_arg raises
        index.lookup.return_value = None

        validate_create_name("Someone Else Entirely", index=index, entity_type=None)

        index.lookup.assert_called_once_with("Someone Else Entirely")

    def test_a_name_that_was_never_demoted_still_passes(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """Counter-example (issue athenaeum#1406 AC1): a guard that refuses
        every create passes a naive assertion and is wrong -- an unrelated
        name in the SAME wiki (with its own retired-name sidecar present)
        must still be approved."""
        wiki = _demoted_wiki(tmp_path, open_test_store(tmp_path))

        index = load_entity_index(wiki, reader=content_reader)
        validate_create_name("Someone Else Entirely", index=index, entity_type="person")

    def test_rolled_back_demotion_is_approved_again(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """Counter-example (issue athenaeum#1406 AC1): a name whose
        demotion was rolled back (the sidecar record removed) must be
        approved again, not refused forever."""
        wiki = _demoted_wiki(tmp_path, open_test_store(tmp_path))
        (wiki / "_retired_names.yaml").unlink()

        index = load_entity_index(wiki, reader=content_reader)
        validate_create_name("dijkstra", index=index, entity_type="person")

    def test_no_index_supplied_skips_the_retired_check(
        self, tmp_path: Path, open_test_store
    ) -> None:
        """Byte-identical-behavior guard, same shape as the uniqueness
        check's own: with index=None every pre-athenaeum#1406 caller is
        unaffected."""
        _demoted_wiki(tmp_path, open_test_store(tmp_path))

        validate_create_name("dijkstra")  # must not raise -- no index given


class TestGateCreateNameClassificationsDemoted:
    def test_demoted_name_is_escalated_not_disambiguated(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """The load-bearing distinction from an ordinary collision: a
        demoted name must NEVER disambiguate into a merge dispatch (there
        is no page left in the wiki to safely fold into) -- it always
        escalates, unlike :class:`CreateNameCollisionError`'s
        known-existing-type branch."""
        wiki = _demoted_wiki(tmp_path, open_test_store(tmp_path))
        index = load_entity_index(wiki, reader=content_reader)
        c = _classified("dijkstra", entity_type="person", observations="A note about dijkstra.")

        outcome = gate_create_name_classifications(
            [c], "raw/ref.md", "A note about dijkstra.", index=index
        )

        assert outcome.kept == []
        assert outcome.disambiguated == ()
        assert outcome.rejected == ()
        assert len(outcome.escalations) == 1
        item = outcome.escalations[0]
        assert item.entity_name == "dijkstra"
        assert item.conflict_type == "name_demoted"
        assert "logs" in item.description
        assert "A note about dijkstra." in item.description

    def test_demoted_name_produces_zero_additional_index_entries(
        self, tmp_path: Path, content_reader, open_test_store
    ) -> None:
        """issue athenaeum#1406 AC3, asserted directly: a corpus fixture
        containing a demoted record plus a raw file mentioning that name
        produces ZERO additional entity-index entries (and therefore zero
        additional tier-1 raw-text mention matches, since
        ``tier1_programmatic_match`` walks ``EntityIndex.items()``) versus
        the same fixture with the record absent -- not inferred from index
        size, but from the escalate-not-disambiguate outcome above plus the
        index staying empty here."""
        wiki = _demoted_wiki(tmp_path, open_test_store(tmp_path))

        index_with_record = load_entity_index(wiki, reader=content_reader)
        assert list(index_with_record.items()) == []

        (wiki / "_retired_names.yaml").unlink()
        index_without_record = load_entity_index(wiki, reader=content_reader)
        assert list(index_without_record.items()) == list(index_with_record.items())
