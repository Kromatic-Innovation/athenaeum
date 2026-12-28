# SPDX-License-Identifier: Apache-2.0
"""Tests for ``athenaeum.dedupe`` — HIGH-confidence person dedupe + merge.

Covers the four cwc-script signals (apollo_id / linkedin / name_exact),
the per-claim ``field_sources`` preservation contract from athenaeum#90, and
idempotency of repeated ``--apply`` runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum.dedupe import (
    DuplicatePair,
    _merge_meta,
    _union_list,
    find_duplicate_persons,
    merge_duplicate_persons,
    owner_signal,
    pairs_from_yaml,
    pairs_to_yaml,
    rewrite_references,
)
from athenaeum.merge_settings import (
    resolve_google_contact_keys,
    resolve_strong_identifier_keys,
)
from athenaeum.models import parse_frontmatter
from athenaeum.storage import dir_view


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


# Worked-example owner config (issue athenaeum#263). These values are the operator's
# instance config used here only as a test fixture — never shipped in source.
OWNER = {
    "uid": "a545c038",
    "google_contact": "people/c765728850212863135",
    "aliases": ["user_tristan", "tristan@example.com", "Tristan Kromer"],
}


def _write_person(
    wiki_root: Path,
    *,
    uid: str,
    name: str,
    apollo_id: str = "",
    linkedin_url: str = "",
    emails: list[str] | None = None,
    source: str | None = None,
    field_sources: dict | None = None,
    extra: dict | None = None,
) -> Path:
    lines = ["---", f"uid: {uid}", "type: person", f"name: {name}"]
    if apollo_id:
        lines.append(f"apollo_id: {apollo_id}")
    if linkedin_url:
        lines.append(f"linkedin_url: {linkedin_url}")
    if emails:
        lines.append("emails:")
        for e in emails:
            lines.append(f"  - {e}")
    if source is not None:
        lines.append(f"source: {source}")
    if field_sources is not None:
        import yaml as _yaml

        lines.append("field_sources:")
        for k, v in field_sources.items():
            # render as nested map
            lines.append(f"  {k}: {_yaml.safe_dump(v).strip()}")
    if extra:
        for k, v in extra.items():
            lines.append(f"{k}: {v}")
    lines.append("---")
    lines.append("")
    lines.append(f"Body for {name}.")
    path = wiki_root / f"{uid}-{name.lower().replace(' ', '-')}.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


@pytest.fixture
def wiki_root(tmp_path: Path) -> Path:
    root = tmp_path / "wiki"
    root.mkdir()
    return root


class TestFindDuplicatePersons:
    def test_apollo_id_match(self, wiki_root: Path) -> None:
        _write_person(wiki_root, uid="aaaa1111", name="Alice Smith", apollo_id="apo-1")
        _write_person(wiki_root, uid="aaaa2222", name="Alice S.", apollo_id="apo-1")
        pairs = find_duplicate_persons(_wiki_store(wiki_root))
        assert len(pairs) == 1
        assert pairs[0].match_signal == "apollo_id"
        assert pairs[0].confidence == "HIGH"
        assert {pairs[0].canonical_uid, pairs[0].absorbed_uid} == {
            "aaaa1111",
            "aaaa2222",
        }

    def test_linkedin_match(self, wiki_root: Path) -> None:
        _write_person(
            wiki_root,
            uid="bbbb1111",
            name="Bob Jones",
            linkedin_url="https://www.linkedin.com/in/bobjones/",
        )
        _write_person(
            wiki_root,
            uid="bbbb2222",
            name="Robert Jones",
            linkedin_url="https://linkedin.com/in/bobjones",
        )
        pairs = find_duplicate_persons(_wiki_store(wiki_root))
        assert len(pairs) == 1
        assert pairs[0].match_signal == "linkedin_url"

    def test_name_exact_match(self, wiki_root: Path) -> None:
        _write_person(wiki_root, uid="cccc1111", name="Carol Diaz")
        _write_person(wiki_root, uid="cccc2222", name="Dr. Carol Diaz")
        pairs = find_duplicate_persons(_wiki_store(wiki_root))
        assert len(pairs) == 1
        assert pairs[0].match_signal == "name_exact"

    def test_no_duplicates(self, wiki_root: Path) -> None:
        _write_person(wiki_root, uid="dddd1111", name="Eve Adams")
        _write_person(wiki_root, uid="dddd2222", name="Frank Brown")
        assert find_duplicate_persons(_wiki_store(wiki_root)) == []

    def test_common_name_4plus_dropped(self, wiki_root: Path) -> None:
        # 4 wikis with the same normalized name → ambiguous, dropped from
        # the HIGH-only public API.
        for i in range(4):
            _write_person(wiki_root, uid=f"eeee000{i}", name="John Smith")
        assert find_duplicate_persons(_wiki_store(wiki_root)) == []

    def test_google_contact_join_key(self, wiki_root: Path) -> None:
        # Two person pages sharing a google_contact are duplicates even
        # with different names and no apollo/linkedin (athenaeum#263). No owner needed.
        _write_person(
            wiki_root,
            uid="gggg1111",
            name="Greg Hall",
            extra={"google_contact": "people/c999"},
        )
        _write_person(
            wiki_root,
            uid="gggg2222",
            name="Gregory Hall",
            extra={"google_contact": "people/c999"},
        )
        pairs = find_duplicate_persons(_wiki_store(wiki_root))
        assert len(pairs) == 1
        assert pairs[0].match_signal == "google_contact"
        assert {pairs[0].canonical_uid, pairs[0].absorbed_uid} == {
            "gggg1111",
            "gggg2222",
        }

    def test_no_google_contact_no_pair(self, wiki_root: Path) -> None:
        # Two persons both lacking google_contact must NOT collide on "".
        _write_person(wiki_root, uid="ngc11111", name="Helen North")
        _write_person(wiki_root, uid="ngc22222", name="Ivan Oates")
        assert find_duplicate_persons(_wiki_store(wiki_root)) == []


class TestOwnerSingleton:
    """Owner auto-bind invariant (issue athenaeum#263, slice D of athenaeum#259)."""

    def _owner_page(self, wiki_root: Path, **kw: object) -> Path:
        return _write_person(
            wiki_root, uid="a545c038", name="Tristan Kromer", **kw  # type: ignore[arg-type]
        )

    def test_owner_named_fragment_autobinds(self, wiki_root: Path) -> None:
        self._owner_page(wiki_root)
        _write_person(wiki_root, uid="frag1111", name="Tristan Kromer")
        pairs = find_duplicate_persons(_wiki_store(wiki_root), owner=OWNER)
        assert len(pairs) == 1
        assert pairs[0].canonical_uid == "a545c038"
        assert pairs[0].absorbed_uid == "frag1111"
        assert pairs[0].match_signal == "owner_name"

    def test_process_context_fragment_autobinds(self, wiki_root: Path) -> None:
        self._owner_page(wiki_root)
        _write_person(
            wiki_root,
            uid="proc1111",
            name="Commit Author Bot",
            extra={"git_author": "tristan@example.com"},
        )
        pairs = find_duplicate_persons(_wiki_store(wiki_root), owner=OWNER)
        assert len(pairs) == 1
        assert pairs[0].canonical_uid == "a545c038"
        assert pairs[0].absorbed_uid == "proc1111"
        assert pairs[0].match_signal == "owner_process"

    def test_configured_google_contact_autobinds(self, wiki_root: Path) -> None:
        # Owner page carries no google_contact; the fragment matches the
        # CONFIGURED owner google_contact → binds via owner_google_contact.
        self._owner_page(wiki_root)
        _write_person(
            wiki_root,
            uid="gc111111",
            name="T. K.",
            extra={"google_contact": "people/c765728850212863135"},
        )
        pairs = find_duplicate_persons(_wiki_store(wiki_root), owner=OWNER)
        assert len(pairs) == 1
        assert pairs[0].canonical_uid == "a545c038"
        assert pairs[0].match_signal == "owner_google_contact"

    def test_user_alias_fragment_autobinds(self, wiki_root: Path) -> None:
        self._owner_page(wiki_root)
        _write_person(
            wiki_root,
            uid="user1111",
            name="Some Handle",
            extra={"aliases": ["user_tristan"]},
        )
        pairs = find_duplicate_persons(_wiki_store(wiki_root), owner=OWNER)
        assert len(pairs) == 1
        assert pairs[0].canonical_uid == "a545c038"
        assert pairs[0].match_signal == "owner_alias"

    def test_owner_forced_canonical_beats_pick(self, wiki_root: Path) -> None:
        # The fragment would win _pick_canonical (it has an apollo_id) but the
        # owner pass runs first and forces the configured owner as canonical.
        self._owner_page(wiki_root)
        _write_person(
            wiki_root,
            uid="zfrag111",
            name="Tristan Kromer",
            apollo_id="apo-9",
            extra={"warm_score": 99},
        )
        pairs = find_duplicate_persons(_wiki_store(wiki_root), owner=OWNER)
        assert len(pairs) == 1
        assert pairs[0].canonical_uid == "a545c038"
        assert pairs[0].absorbed_uid == "zfrag111"

    def test_non_owner_person_not_absorbed(self, wiki_root: Path) -> None:
        # False-positive guard: a random new person sharing nothing with the
        # owner must NEVER bind to the owner.
        self._owner_page(wiki_root)
        _write_person(
            wiki_root,
            uid="jane1111",
            name="Jane Doe",
            extra={"git_author": "jane@example.com"},
        )
        assert find_duplicate_persons(_wiki_store(wiki_root), owner=OWNER) == []

    def test_shared_first_name_not_absorbed(self, wiki_root: Path) -> None:
        # A stranger sharing only the owner's FIRST name must NOT bind
        # (load-bearing invariant — pinned so a future token-subset change
        # cannot silently regress it).
        self._owner_page(wiki_root)
        _write_person(wiki_root, uid="bumg1111", name="Tristan Bumgarner")
        assert find_duplicate_persons(_wiki_store(wiki_root), owner=OWNER) == []

    def test_single_token_alias_does_not_absorb_stranger(self, wiki_root: Path) -> None:
        # A misconfigured single-token name alias must not auto-bind every
        # same-named stranger to the owner.
        single_owner = {"uid": "a545c038", "google_contact": "", "aliases": ["Tristan"]}
        self._owner_page(wiki_root)
        _write_person(wiki_root, uid="jones111", name="Tristan Jones")
        assert find_duplicate_persons(_wiki_store(wiki_root), owner=single_owner) == []

    def test_inert_when_owner_unset(self, wiki_root: Path) -> None:
        # Same process-context fragment, but no owner configured → no bind.
        self._owner_page(wiki_root)
        _write_person(
            wiki_root,
            uid="proc2222",
            name="Commit Author Bot",
            extra={"git_author": "tristan@example.com"},
        )
        assert find_duplicate_persons(_wiki_store(wiki_root)) == []
        assert find_duplicate_persons(_wiki_store(wiki_root), owner=None) == []

    def test_canonical_owner_missing_is_noop(self, wiki_root: Path) -> None:
        # Owner configured but the canonical owner page is absent → cannot
        # merge into a nonexistent page; owner binding is skipped.
        _write_person(
            wiki_root,
            uid="proc3333",
            name="Commit Author Bot",
            extra={"git_author": "tristan@example.com"},
        )
        assert find_duplicate_persons(_wiki_store(wiki_root), owner=OWNER) == []

    def test_autobind_merge_is_git_recoverable_provenance(
        self, wiki_root: Path
    ) -> None:
        # The owner pair flows through the existing merge machinery: the
        # absorbed uid lands in merged_from on the canonical owner page.
        cpath = self._owner_page(wiki_root)
        _write_person(wiki_root, uid="frag9999", name="Tristan Kromer")
        pairs = find_duplicate_persons(_wiki_store(wiki_root), owner=OWNER)
        report = merge_duplicate_persons(pairs, apply=True, store=_wiki_store(wiki_root))
        assert report.merged == 1
        meta, _body = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        assert "frag9999" in (meta.get("merged_from") or [])


class TestOwnerSignal:
    def test_inert_without_owner(self) -> None:
        assert owner_signal({"name": "Tristan Kromer"}, None) is None

    def test_uid_match(self) -> None:
        assert owner_signal({"uid": "a545c038"}, OWNER) == "owner_uid"

    def test_name_alias_match(self) -> None:
        assert owner_signal({"name": "Tristan Kromer"}, OWNER) == "owner_name"

    def test_process_field_match(self) -> None:
        assert (
            owner_signal({"git_author": "tristan@example.com"}, OWNER)
            == "owner_process"
        )

    def test_random_person_no_signal(self) -> None:
        assert (
            owner_signal({"name": "Jane Doe", "git_author": "jane@example.com"}, OWNER)
            is None
        )

    def test_shared_first_name_no_signal(self) -> None:
        assert owner_signal({"name": "Tristan Bumgarner"}, OWNER) is None

    def test_single_token_alias_excluded_from_name_match(self) -> None:
        single_owner = {"uid": "x", "google_contact": "", "aliases": ["Tristan"]}
        assert owner_signal({"name": "Tristan Jones"}, single_owner) is None

    def test_user_namespace_is_owner_by_design(self) -> None:
        # Single-owner KB contract: the user_* namespace is always the owner,
        # even an unfamiliar handle. Pinned intentionally.
        assert owner_signal({"name": "user_someoneelse"}, OWNER) == "owner_alias"


class TestMergePreservesFieldSources:
    def test_list_union_preserves_per_value_attribution(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="11111111",
            name="Alice Canon",
            apollo_id="apo-x",
            emails=["alice@example.com"],
            field_sources={"emails": "google:contact-1"},
        )
        apath = _write_person(
            wiki_root,
            uid="22222222",
            name="Alice C",
            apollo_id="apo-x",
            emails=["alice@example.net"],
            field_sources={"emails": "linkedin:profile-2"},
        )
        # Force canonical = 11111111 by giving it more emails / apollo
        pair = DuplicatePair(
            canonical_uid="11111111",
            absorbed_uid="22222222",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        report = merge_duplicate_persons([pair], apply=True)
        assert report.merged == 1
        meta, _body = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        # Union of emails preserved
        assert "alice@example.com" in meta["emails"]
        assert "alice@example.net" in meta["emails"]
        # Per-value attribution (athenaeum#102): emails is a list field, so the
        # writer emits the new per-value list-of-records shape.
        # Canonical-wins-per-value: alice@example.com → google,
        # alice@example.net → linkedin (carried over from absorbed).
        emails_fs = meta["field_sources"]["emails"]
        assert isinstance(emails_fs, list)
        by_value = {entry["value"]: entry["source"] for entry in emails_fs}
        assert by_value["alice@example.com"] == "google:contact-1"
        assert by_value["alice@example.net"] == "linkedin:profile-2"

    def test_absorbed_only_field_sources_carries_forward(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="33333333",
            name="Bob Canon",
            apollo_id="apo-y",
            emails=["bob@example.com"],
            source="claude:session-canon",
        )
        apath = _write_person(
            wiki_root,
            uid="44444444",
            name="Bob C",
            apollo_id="apo-y",
            emails=["bob@example.net"],
            source="apollo:export-2026",
            field_sources={"emails": "apollo:export-2026"},
        )
        pair = DuplicatePair(
            canonical_uid="33333333",
            absorbed_uid="44444444",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        # Absorbed-only emails attribution carried forward in the
        # per-value list shape (athenaeum#102). Canonical's emails value
        # (bob@example.com) has no source on either side, so it's
        # omitted; absorbed's value carries its source forward.
        emails_fs = meta["field_sources"]["emails"]
        assert isinstance(emails_fs, list)
        by_value = {entry["value"]: entry["source"] for entry in emails_fs}
        assert by_value["bob@example.net"] == "apollo:export-2026"
        # Wiki-level source: canonical wins
        assert meta["source"] == "claude:session-canon"
        # Absorbed source archived in audit trail
        assert meta["merged_from_sources"]["44444444"] == "apollo:export-2026"
        # Audit trail uid recorded
        assert "44444444" in meta["merged_from"]


class TestPerValueFieldSourcesMerge:
    """Per-value ``field_sources`` for list fields — issue athenaeum#102."""

    @staticmethod
    def _write_person_with_per_value(
        wiki_root: Path,
        *,
        uid: str,
        name: str,
        apollo_id: str,
        emails: list[str],
        per_value_emails: list[dict],
    ) -> Path:
        import yaml as _yaml

        fs_yaml = _yaml.safe_dump(
            {"emails": per_value_emails}, default_flow_style=False, sort_keys=False
        )
        fs_indented = "\n".join("  " + ln for ln in fs_yaml.rstrip().splitlines())
        emails_block = "\n".join(f"  - {e}" for e in emails)
        text = (
            "---\n"
            f"uid: {uid}\n"
            "type: person\n"
            f"name: {name}\n"
            f"apollo_id: {apollo_id}\n"
            "emails:\n"
            f"{emails_block}\n"
            "field_sources:\n"
            f"{fs_indented}\n"
            "---\n"
            "\n"
            f"Body for {name}.\n"
        )
        path = wiki_root / f"{uid}-{name.lower().replace(' ', '-')}.md"
        path.write_text(text, encoding="utf-8")
        return path

    def test_disjoint_per_value_sources_both_preserved(self, wiki_root: Path) -> None:
        cpath = self._write_person_with_per_value(
            wiki_root,
            uid="pv111111",
            name="Pat Canon",
            apollo_id="apo-pv",
            emails=["pat@example.com"],
            per_value_emails=[
                {"value": "pat@example.com", "source": "google:contact-pat"},
            ],
        )
        apath = self._write_person_with_per_value(
            wiki_root,
            uid="pv222222",
            name="Pat C",
            apollo_id="apo-pv",
            emails=["pat@example.net"],
            per_value_emails=[
                {"value": "pat@example.net", "source": "linkedin:pat-handle"},
            ],
        )
        pair = DuplicatePair(
            canonical_uid="pv111111",
            absorbed_uid="pv222222",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        emails_fs = meta["field_sources"]["emails"]
        assert isinstance(emails_fs, list)
        by_value = {e["value"]: e["source"] for e in emails_fs}
        assert by_value == {
            "pat@example.com": "google:contact-pat",
            "pat@example.net": "linkedin:pat-handle",
        }

    def test_overlapping_per_value_canonical_wins(self, wiki_root: Path) -> None:
        cpath = self._write_person_with_per_value(
            wiki_root,
            uid="pv333333",
            name="Pat Canon",
            apollo_id="apo-ov",
            emails=["shared@example.org", "canon-only@example.org"],
            per_value_emails=[
                {"value": "shared@example.org", "source": "google:canon"},
                {"value": "canon-only@example.org", "source": "google:canon-only"},
            ],
        )
        apath = self._write_person_with_per_value(
            wiki_root,
            uid="pv444444",
            name="Pat C",
            apollo_id="apo-ov",
            emails=["shared@example.org", "absorb-only@example.org"],
            per_value_emails=[
                {"value": "shared@example.org", "source": "linkedin:absorb"},
                {"value": "absorb-only@example.org", "source": "linkedin:absorb-only"},
            ],
        )
        pair = DuplicatePair(
            canonical_uid="pv333333",
            absorbed_uid="pv444444",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        by_value = {e["value"]: e["source"] for e in meta["field_sources"]["emails"]}
        # Canonical wins for shared values
        assert by_value["shared@example.org"] == "google:canon"
        assert by_value["canon-only@example.org"] == "google:canon-only"
        assert by_value["absorb-only@example.org"] == "linkedin:absorb-only"

    def test_legacy_canonical_plus_new_incoming_emits_new_shape(
        self, wiki_root: Path
    ) -> None:
        # Canonical has legacy single-source; absorbed has per-value.
        cpath = _write_person(
            wiki_root,
            uid="pv555555",
            name="Pat Legacy",
            apollo_id="apo-mix",
            emails=["legacy@example.org"],
            field_sources={"emails": "google:legacy-source"},
        )
        apath = self._write_person_with_per_value(
            wiki_root,
            uid="pv666666",
            name="Pat L",
            apollo_id="apo-mix",
            emails=["new@example.org"],
            per_value_emails=[
                {"value": "new@example.org", "source": "linkedin:new-source"},
            ],
        )
        pair = DuplicatePair(
            canonical_uid="pv555555",
            absorbed_uid="pv666666",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        emails_fs = meta["field_sources"]["emails"]
        # Writer emits new per-value shape regardless of canonical's
        # legacy input shape.
        assert isinstance(emails_fs, list)
        by_value = {e["value"]: e["source"] for e in emails_fs}
        # Canonical legacy broadcasts across canonical's values.
        assert by_value["legacy@example.org"] == "google:legacy-source"
        # Absorbed's per-value entry carries forward.
        assert by_value["new@example.org"] == "linkedin:new-source"


class TestSocialUrlCoalesce:
    """Regression for athenaeum#106 — twitter_url / github_url were silently dropped."""

    def test_absorbed_only_social_urls_carry_forward(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="s1111111",
            name="Social Canon",
            apollo_id="apo-soc",
        )
        apath = _write_person(
            wiki_root,
            uid="s2222222",
            name="Social C",
            apollo_id="apo-soc",
            extra={
                "twitter_url": "https://twitter.com/socialabsorb",
                "github_url": "https://github.com/socialabsorb",
            },
        )
        pair = DuplicatePair(
            canonical_uid="s1111111",
            absorbed_uid="s2222222",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        assert meta["twitter_url"] == "https://twitter.com/socialabsorb"
        assert meta["github_url"] == "https://github.com/socialabsorb"

    def test_canonical_social_urls_win(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="s3333333",
            name="Social Canon2",
            apollo_id="apo-soc2",
            extra={
                "twitter_url": "https://twitter.com/canonical",
                "github_url": "https://github.com/canonical",
            },
        )
        apath = _write_person(
            wiki_root,
            uid="s4444444",
            name="Social C",
            apollo_id="apo-soc2",
            extra={
                "twitter_url": "https://twitter.com/absorbed",
                "github_url": "https://github.com/absorbed",
            },
        )
        pair = DuplicatePair(
            canonical_uid="s3333333",
            absorbed_uid="s4444444",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        assert meta["twitter_url"] == "https://twitter.com/canonical"
        assert meta["github_url"] == "https://github.com/canonical"


class TestIdempotency:
    def test_apply_twice_is_noop(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="55555555",
            name="Carol Canon",
            apollo_id="apo-z",
        )
        apath = _write_person(
            wiki_root,
            uid="66666666",
            name="Carol C",
            apollo_id="apo-z",
        )
        pair = DuplicatePair(
            canonical_uid="55555555",
            absorbed_uid="66666666",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        r1 = merge_duplicate_persons([pair], apply=True)
        assert r1.merged == 1
        assert not apath.exists()
        # Second run: absorbed is gone → already_merged path.
        r2 = merge_duplicate_persons([pair], apply=True)
        assert r2.merged == 0
        assert r2.already_merged == 1


class TestReportRoundtrip:
    def test_yaml_roundtrip(self, wiki_root: Path) -> None:
        _write_person(wiki_root, uid="77777777", name="Dee", apollo_id="apo-q")
        _write_person(wiki_root, uid="88888888", name="Dee", apollo_id="apo-q")
        pairs = find_duplicate_persons(_wiki_store(wiki_root))
        text = pairs_to_yaml(pairs)
        roundtripped = pairs_from_yaml(text)
        assert len(roundtripped) == 1
        assert roundtripped[0].canonical_uid == pairs[0].canonical_uid
        assert roundtripped[0].absorbed_uid == pairs[0].absorbed_uid
        assert roundtripped[0].match_signal == pairs[0].match_signal


class TestMaxMerge:
    def test_warm_score_takes_max(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="m1111111",
            name="Max Canon",
            apollo_id="apo-m",
            extra={
                "warm_score": 0.4,
                "last_touch": "2026-01-01",
                "updated": "2026-01-01",
            },
        )
        apath = _write_person(
            wiki_root,
            uid="m2222222",
            name="Max C",
            apollo_id="apo-m",
            extra={
                "warm_score": 0.9,
                "last_touch": "2026-04-15",
                "updated": "2026-04-15",
            },
        )
        pair = DuplicatePair(
            canonical_uid="m1111111",
            absorbed_uid="m2222222",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        assert float(meta["warm_score"]) == 0.9
        assert str(meta["last_touch"]) == "2026-04-15"
        # `updated` is stamped to today on merge — must be >= absorbed's
        assert str(meta["updated"]) >= "2026-04-15"

    def test_max_keeps_canonical_when_larger(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="m3333333",
            name="Max2 Canon",
            apollo_id="apo-m2",
            extra={"warm_score": 0.95, "last_touch": "2026-05-01"},
        )
        apath = _write_person(
            wiki_root,
            uid="m4444444",
            name="Max2 C",
            apollo_id="apo-m2",
            extra={"warm_score": 0.1, "last_touch": "2025-01-01"},
        )
        pair = DuplicatePair(
            canonical_uid="m3333333",
            absorbed_uid="m4444444",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        assert float(meta["warm_score"]) == 0.95
        assert str(meta["last_touch"]) == "2026-05-01"


class TestCoalesceOnGap:
    def test_apollo_id_filled_from_absorbed(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="g1111111",
            name="Gap Canon",
            linkedin_url="https://linkedin.com/in/gap",
        )
        apath = _write_person(
            wiki_root,
            uid="g2222222",
            name="Gap C",
            apollo_id="apo-gap",
            linkedin_url="https://linkedin.com/in/gap",
        )
        pair = DuplicatePair(
            canonical_uid="g1111111",
            absorbed_uid="g2222222",
            match_signal="linkedin_url",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        assert meta["apollo_id"] == "apo-gap"

    def test_linkedin_url_filled_from_absorbed(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="g3333333",
            name="Gap2 Canon",
            apollo_id="apo-shared",
        )
        apath = _write_person(
            wiki_root,
            uid="g4444444",
            name="Gap2 C",
            apollo_id="apo-shared",
            linkedin_url="https://linkedin.com/in/gap2",
        )
        pair = DuplicatePair(
            canonical_uid="g3333333",
            absorbed_uid="g4444444",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        meta, _ = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        assert meta["linkedin_url"] == "https://linkedin.com/in/gap2"


class TestBodyMerge:
    def test_body_concatenated_under_merged_from_heading(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="b1111111",
            name="Body Canon",
            apollo_id="apo-b",
        )
        apath = _write_person(
            wiki_root,
            uid="b2222222",
            name="Body C",
            apollo_id="apo-b",
        )
        pair = DuplicatePair(
            canonical_uid="b1111111",
            absorbed_uid="b2222222",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        merge_duplicate_persons([pair], apply=True)
        _meta, body = parse_frontmatter(cpath.read_text(encoding="utf-8"))
        # Canonical body preserved
        assert "Body for Body Canon." in body
        # Absorbed body appended under heading with absorbed uid
        assert "## Merged from b2222222" in body
        assert "Body for Body C." in body
        # Heading appears AFTER canonical body
        assert body.index("Body for Body Canon.") < body.index(
            "## Merged from b2222222"
        )


class TestUnionList:
    def test_dedup_strings(self) -> None:
        assert _union_list(["a", "b"], ["b", "c"]) == ["a", "b", "c"]

    def test_canonical_first_order(self) -> None:
        assert _union_list(["x", "y"], ["a", "y"]) == ["x", "y", "a"]

    def test_dedup_dicts_by_repr(self) -> None:
        d1 = {"k": 1}
        d2 = {"k": 2}
        d1_dup = {"k": 1}
        out = _union_list([d1, d2], [d1_dup, {"k": 3}])
        assert len(out) == 3
        assert {"k": 1} in out
        assert {"k": 2} in out
        assert {"k": 3} in out

    def test_handles_none(self) -> None:
        assert _union_list(None, ["a"]) == ["a"]
        assert _union_list(["a"], None) == ["a"]
        assert _union_list(None, None) == []


class TestPairsFromYamlMalformed:
    def test_missing_canonical_uid_raises(self) -> None:
        bad = "- absorbed_uid: x\n  match_signal: apollo_id\n"
        with pytest.raises((ValueError, KeyError)):
            pairs_from_yaml(bad)

    def test_wrong_top_level_type_raises(self) -> None:
        with pytest.raises(ValueError, match="YAML list"):
            pairs_from_yaml("canonical_uid: foo\nabsorbed_uid: bar\n")

    def test_entry_not_dict_raises(self) -> None:
        with pytest.raises(ValueError, match="must be a dict"):
            pairs_from_yaml("- just_a_string\n- another\n")

    def test_malformed_yaml_raises(self) -> None:
        import yaml as _yaml

        with pytest.raises(_yaml.YAMLError):
            pairs_from_yaml("- canonical_uid: [unclosed\n")


class TestNonPersonFilter:
    def test_only_person_pairs_surface(self, wiki_root: Path) -> None:
        # Two real person duplicates
        _write_person(wiki_root, uid="p1111111", name="Person Dup", apollo_id="apo-p")
        _write_person(wiki_root, uid="p2222222", name="Person Dup", apollo_id="apo-p")
        # Company wikis sharing a "name" — must NOT be returned
        (wiki_root / "co1.md").write_text(
            "---\nuid: co111111\ntype: company\nname: Acme Corp\n---\n\nbody\n",
            encoding="utf-8",
        )
        (wiki_root / "co2.md").write_text(
            "---\nuid: co222222\ntype: company\nname: Acme Corp\n---\n\nbody\n",
            encoding="utf-8",
        )
        # Concept wikis sharing a name — must NOT be returned
        (wiki_root / "concept1.md").write_text(
            "---\nuid: cn111111\ntype: concept\nname: Lean Startup\n---\n\nbody\n",
            encoding="utf-8",
        )
        (wiki_root / "concept2.md").write_text(
            "---\nuid: cn222222\ntype: concept\nname: Lean Startup\n---\n\nbody\n",
            encoding="utf-8",
        )
        # Person row with empty name — must be skipped
        (wiki_root / "blank-name.md").write_text(
            '---\nuid: pblnk111\ntype: person\nname: ""\n---\n\nbody\n',
            encoding="utf-8",
        )
        # Person row with empty uid — must be skipped
        (wiki_root / "blank-uid.md").write_text(
            '---\nuid: ""\ntype: person\nname: Ghost Person\n---\n\nbody\n',
            encoding="utf-8",
        )

        pairs = find_duplicate_persons(_wiki_store(wiki_root))
        assert len(pairs) == 1
        assert {pairs[0].canonical_uid, pairs[0].absorbed_uid} == {
            "p1111111",
            "p2222222",
        }


class TestDryRun:
    def test_dry_run_does_not_modify(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root,
            uid="99999999",
            name="Ed",
            apollo_id="apo-r",
        )
        apath = _write_person(
            wiki_root,
            uid="aaaaaaaa",
            name="Ed",
            apollo_id="apo-r",
        )
        before_c = cpath.read_text()
        before_a = apath.read_text()
        pair = DuplicatePair(
            canonical_uid="99999999",
            absorbed_uid="aaaaaaaa",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )
        report = merge_duplicate_persons([pair], apply=False)
        assert report.dry_run is True
        assert report.merged == 1  # counted as would-merge
        assert cpath.read_text() == before_c
        assert apath.read_text() == before_a


class TestRewriteReferences:
    """Cross-uid reference rewrites on persons --apply (athenaeum#103).

    Restores parity with the cwc-side merge_duplicate_persons.py
    rewrite_references helper.
    """

    def _scenario(self, wiki_root: Path) -> tuple[Path, Path, Path, Path]:
        canonical = _write_person(
            wiki_root,
            uid="aaaa1111",
            name="Alice",
            apollo_id="apo-shared",
        )
        absorbed = _write_person(
            wiki_root,
            uid="bbbb2222",
            name="Alice",
            apollo_id="apo-shared",
        )
        # Sibling C — body link to absorbed uid.
        sibling_c = wiki_root / "cccc3333-charlie.md"
        sibling_c.write_text(
            "---\nuid: cccc3333\ntype: person\nname: Charlie\n---\n\n"
            "Charlie met [[bbbb2222]] last week.\n",
            encoding="utf-8",
        )
        # Sibling D — frontmatter list mention.
        sibling_d = wiki_root / "dddd4444-dana.md"
        sibling_d.write_text(
            "---\nuid: dddd4444\ntype: person\nname: Dana\n"
            "mentioned_persons:\n  - bbbb2222\n  - xxxx9999\n---\n\nbody\n",
            encoding="utf-8",
        )
        return canonical, absorbed, sibling_c, sibling_d

    def test_apply_rewrites_body_and_frontmatter(self, wiki_root: Path) -> None:
        canonical, absorbed, sibling_c, sibling_d = self._scenario(wiki_root)
        pair = DuplicatePair(
            canonical_uid="aaaa1111",
            absorbed_uid="bbbb2222",
            match_signal="apollo_id",
            canonical_path=str(canonical),
            absorbed_path=str(absorbed),
        )
        report = merge_duplicate_persons([pair], apply=True, store=_wiki_store(wiki_root))
        assert report.merged == 1
        assert report.references_rewritten == 2
        assert "[[aaaa1111]]" in sibling_c.read_text()
        assert "[[bbbb2222]]" not in sibling_c.read_text()
        d_meta, _ = parse_frontmatter(sibling_d.read_text())
        assert d_meta["mentioned_persons"] == ["aaaa1111", "xxxx9999"]
        # Absorbed file deleted (existing dedupe contract).
        assert not absorbed.exists()
        # Canonical's merged_from audit trail intact.
        c_meta, _ = parse_frontmatter(canonical.read_text())
        assert c_meta["merged_from"] == ["bbbb2222"]

    def test_idempotent_second_apply(self, wiki_root: Path) -> None:
        canonical, absorbed, sibling_c, sibling_d = self._scenario(wiki_root)
        pair = DuplicatePair(
            canonical_uid="aaaa1111",
            absorbed_uid="bbbb2222",
            match_signal="apollo_id",
            canonical_path=str(canonical),
            absorbed_path=str(absorbed),
        )
        merge_duplicate_persons([pair], apply=True, store=_wiki_store(wiki_root))
        # Re-run: absorbed file is gone (already_merged); references are
        # already rewritten so the sweep should also be a no-op.
        report2 = merge_duplicate_persons([pair], apply=True, store=_wiki_store(wiki_root))
        assert report2.already_merged == 1
        assert report2.merged == 0
        assert report2.references_rewritten == 0
        # Direct rewrite_references re-run is also a no-op.
        n = rewrite_references(
            absorbed_uid="bbbb2222",
            canonical_uid="aaaa1111",
            canonical_path=canonical,
            wiki_view=dir_view(wiki_root),
        )
        assert n == 0

    def test_skip_canonical_preserves_audit_trail(self, wiki_root: Path) -> None:
        # Canonical body deliberately mentions the absorbed uid (defensive
        # — would normally only appear via the merged_from header).
        canonical = wiki_root / "aaaa1111-alice.md"
        canonical.write_text(
            "---\nuid: aaaa1111\ntype: person\nname: Alice\n"
            "merged_from:\n  - bbbb2222\n---\n\n"
            "## Merged from bbbb2222\n\nbody snippet\n",
            encoding="utf-8",
        )
        before = canonical.read_text()
        n = rewrite_references(
            absorbed_uid="bbbb2222",
            canonical_uid="aaaa1111",
            canonical_path=canonical,
            wiki_view=dir_view(wiki_root),
        )
        assert n == 0
        assert canonical.read_text() == before

    def test_skip_underscore_files(self, wiki_root: Path) -> None:
        canonical = _write_person(
            wiki_root, uid="aaaa1111", name="Alice", apollo_id="apo-shared"
        )
        archive = wiki_root / "_archive.md"
        archive.write_text("Old reference to bbbb2222 lives here.\n", encoding="utf-8")
        before = archive.read_text()
        n = rewrite_references(
            absorbed_uid="bbbb2222",
            canonical_uid="aaaa1111",
            canonical_path=canonical,
            wiki_view=dir_view(wiki_root),
        )
        assert n == 0
        assert archive.read_text() == before

    def test_dry_run_counts_without_writing(self, wiki_root: Path) -> None:
        canonical, absorbed, sibling_c, sibling_d = self._scenario(wiki_root)
        before_c = sibling_c.read_text()
        before_d = sibling_d.read_text()
        pair = DuplicatePair(
            canonical_uid="aaaa1111",
            absorbed_uid="bbbb2222",
            match_signal="apollo_id",
            canonical_path=str(canonical),
            absorbed_path=str(absorbed),
        )
        report = merge_duplicate_persons([pair], apply=False, store=_wiki_store(wiki_root))
        assert report.dry_run is True
        assert report.merged == 1
        # The absorbed page is still on disk, but a real run would have deleted it:
        # siblings C + D, as test_apply_rewrites_body_and_frontmatter counts.
        assert report.references_rewritten == 2
        # Files unchanged.
        assert sibling_c.read_text() == before_c
        assert sibling_d.read_text() == before_d
        assert absorbed.exists()


class TestConfigDrivenGoogleContactKeys:
    """Issue athenaeum#269: extra Google-contact namespace join keys are config-driven.

    The two operator-specific variant field-names that used to be hardcoded
    in ``dedupe._GOOGLE_KEYS`` (``google_contact_kromatic`` /
    ``google_contact_tristankromer``) are purged from source. Behavior for a
    configured operator is preserved by threading the variant field-names in
    from ``dedupe.google_contact_keys`` config. These worked-example values
    live here AS A FIXTURE only.
    """

    # The exact variant field-names that were previously hardcoded in source.
    WORKED_EXAMPLE_KEYS = ["google_contact_kromatic", "google_contact_tristankromer"]

    def test_resolver_defaults_empty(self) -> None:
        assert resolve_google_contact_keys(None) == []
        assert resolve_google_contact_keys({}) == []
        assert resolve_google_contact_keys({"dedupe": {}}) == []
        assert resolve_google_contact_keys({"dedupe": {"google_contact_keys": "x"}}) == []

    def test_resolver_reads_and_cleans_list(self) -> None:
        cfg = {"dedupe": {"google_contact_keys": ["  gc_a ", "", "gc_b", None]}}
        assert resolve_google_contact_keys(cfg) == ["gc_a", "gc_b"]

    def test_configured_variant_keys_coalesce(self) -> None:
        # Absorbed carries a variant field the canonical lacks. With the
        # variant configured, the merge coalesces it onto canonical.
        canonical = {"google_contact": "people/c-can", "name": "Ada Lovelace"}
        absorbed = {
            "google_contact": "people/c-can",
            "google_contact_kromatic": "people/c-variant",
            "name": "Ada Lovelace",
        }
        out = _merge_meta(
            canonical, absorbed, "abs-uid", google_contact_keys=self.WORKED_EXAMPLE_KEYS
        )
        assert out["google_contact_kromatic"] == "people/c-variant"

    def test_variant_copied_when_base_google_contact_differs(self) -> None:
        # The special copy block: canonical and absorbed have DIFFERENT base
        # google_contact (merged via another signal); absorbed's variant key
        # is copied onto canonical when configured. This is the exact prior
        # behavior of the now-removed hardcoded loop.
        canonical = {"google_contact": "people/c-can", "name": "Ada Lovelace"}
        absorbed = {
            "google_contact": "people/c-abs",
            "google_contact_tristankromer": "people/c-variant",
            "name": "Ada Lovelace",
        }
        out = _merge_meta(
            canonical, absorbed, "abs-uid", google_contact_keys=self.WORKED_EXAMPLE_KEYS
        )
        assert out["google_contact_tristankromer"] == "people/c-variant"

    def test_generic_variant_name_works(self) -> None:
        # The mechanism is not tied to the old literal names: any configured
        # field-name is honored, proving the key list is genuinely generic.
        canonical = {"google_contact": "people/c-can", "name": "Ada Lovelace"}
        absorbed = {
            "google_contact": "people/c-abs",
            "google_contact_acme": "people/c-variant",
            "name": "Ada Lovelace",
        }
        out = _merge_meta(
            canonical, absorbed, "abs-uid", google_contact_keys=["google_contact_acme"]
        )
        assert out["google_contact_acme"] == "people/c-variant"

    def test_unconfigured_variant_not_carried(self) -> None:
        # Default (no extra keys configured, e.g. a fresh install): an
        # unknown variant field on absorbed is NOT coalesced. No personal
        # namespace literal is needed for the default path.
        canonical = {"google_contact": "people/c-can", "name": "Ada Lovelace"}
        absorbed = {
            "google_contact": "people/c-abs",
            "google_contact_kromatic": "people/c-variant",
            "name": "Ada Lovelace",
        }
        out = _merge_meta(canonical, absorbed, "abs-uid")
        assert "google_contact_kromatic" not in out


class TestOwnerAddressGuard:
    """The merge must not union an owner address onto a non-owner page.

    Context (issue athenaeum#1739): a contaminated import fragment carries the
    operator's own mailbox alongside a correct handle. ``emails`` is a
    list-union key, so the merge previously propagated that address onto
    whichever unrelated contact the fragment absorbed into — a record that
    then passes every downstream check while silently attributing the
    operator's mailbox to a stranger.

    ``OWNER`` above carries ``tristan@example.com`` in its ``aliases``; the
    ``emails``-keyed owner list is exercised separately below so both
    sources of an owner address are pinned.
    """

    STRANGER_ADDRESS = "ada@lovelace.example"

    def test_absorbed_owner_address_is_not_unioned_onto_a_stranger(self) -> None:
        # The issue's counter-example: two NON-owner records, the absorbed
        # one contaminated. The merged result must not list the operator.
        canonical = {"uid": "c0ffee01", "name": "Ada Lovelace"}
        absorbed = {
            "uid": "c0ffee02",
            "name": "Ada Lovelace",
            "emails": [self.STRANGER_ADDRESS, "tristan@example.com"],
        }
        out = _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER)
        assert out["emails"] == [self.STRANGER_ADDRESS]

    def test_owner_address_already_on_canonical_is_not_rewritten_back(self) -> None:
        # The guard filters the value WRITTEN, not just absorbed's
        # contribution — otherwise a canonical page that was contaminated
        # first keeps the address merely by having held it.
        canonical = {
            "uid": "c0ffee01",
            "name": "Ada Lovelace",
            "emails": ["tristan@example.com"],
        }
        absorbed = {
            "uid": "c0ffee02",
            "name": "Ada Lovelace",
            "emails": [self.STRANGER_ADDRESS],
        }
        out = _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER)
        assert out["emails"] == [self.STRANGER_ADDRESS]

    def test_all_owner_addresses_collapses_to_empty_not_to_stale(self) -> None:
        # Regression guard on the write path: when every entry is dropped
        # the key must be written empty, not left holding canonical's
        # pre-merge value.
        canonical = {
            "uid": "c0ffee01",
            "name": "Ada Lovelace",
            "emails": ["tristan@example.com"],
        }
        absorbed = {"uid": "c0ffee02", "name": "Ada Lovelace"}
        out = _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER)
        assert out["emails"] == []

    def test_match_is_case_and_whitespace_insensitive(self) -> None:
        canonical = {"uid": "c0ffee01", "name": "Ada Lovelace"}
        absorbed = {
            "uid": "c0ffee02",
            "name": "Ada Lovelace",
            "emails": ["  TRISTAN@Example.COM  "],
        }
        out = _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER)
        assert out["emails"] == []

    def test_owner_emails_config_key_is_honored(self) -> None:
        # The other source of an owner address: an explicit ``emails`` list
        # on the resolved owner, with no matching alias.
        owner = {
            "uid": "a545c038",
            "google_contact": "",
            "aliases": [],
            "emails": ["ops@example.com"],
        }
        canonical = {"uid": "c0ffee01", "name": "Ada Lovelace"}
        absorbed = {
            "uid": "c0ffee02",
            "name": "Ada Lovelace",
            "emails": [self.STRANGER_ADDRESS, "ops@example.com"],
        }
        out = _merge_meta(canonical, absorbed, "c0ffee02", owner=owner)
        assert out["emails"] == [self.STRANGER_ADDRESS]

    def test_merging_into_the_owners_own_page_keeps_owner_addresses(self) -> None:
        # athenaeum#263's owner auto-bind path is unchanged: the owner's own
        # canonical page is exactly where these addresses belong.
        canonical = {"uid": OWNER["uid"], "name": "Tristan Kromer"}
        absorbed = {
            "uid": "c0ffee02",
            "name": "Tristan Kromer",
            "emails": ["tristan@example.com"],
        }
        out = _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER)
        assert out["emails"] == ["tristan@example.com"]

    def test_owner_page_recognized_by_alias_not_only_by_uid(self) -> None:
        # "Is this the owner" is the athenaeum#263 owner_signal, so a canonical
        # owner page identified by a non-uid signal also keeps its addresses.
        canonical = {"uid": "deadbeef", "name": "user_tristan"}
        assert owner_signal(canonical, OWNER) is not None
        absorbed = {
            "uid": "c0ffee02",
            "name": "user_tristan",
            "emails": ["tristan@example.com"],
        }
        out = _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER)
        assert out["emails"] == ["tristan@example.com"]

    def test_no_owner_configured_is_inert(self) -> None:
        # AC4: with owner=None the merge behaves exactly as before — the
        # union is untouched, contaminated or not.
        canonical = {"uid": "c0ffee01", "name": "Ada Lovelace"}
        absorbed = {
            "uid": "c0ffee02",
            "name": "Ada Lovelace",
            "emails": [self.STRANGER_ADDRESS, "tristan@example.com"],
        }
        out = _merge_meta(canonical, absorbed, "c0ffee02")
        assert out["emails"] == [self.STRANGER_ADDRESS, "tristan@example.com"]
        out_explicit_none = _merge_meta(canonical, absorbed, "c0ffee02", owner=None)
        assert out_explicit_none["emails"] == out["emails"]

    def test_non_owner_addresses_are_untouched(self) -> None:
        # The guard is an exclusion list of the owner's OWN addresses, not a
        # general address filter: everyone else's addresses still union.
        canonical = {
            "uid": "c0ffee01",
            "name": "Ada Lovelace",
            "emails": [self.STRANGER_ADDRESS],
        }
        absorbed = {
            "uid": "c0ffee02",
            "name": "Ada Lovelace",
            "emails": ["ada@example.org"],
        }
        out = _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER)
        assert out["emails"] == [self.STRANGER_ADDRESS, "ada@example.org"]

    def test_other_list_union_keys_are_not_filtered(self) -> None:
        # Scope check: only ``emails`` is guarded. Dropping owner handles
        # from ``aliases`` would break the athenaeum#263 alias machinery.
        canonical = {"uid": "c0ffee01", "name": "Ada Lovelace"}
        absorbed = {
            "uid": "c0ffee02",
            "name": "Ada Lovelace",
            "aliases": ["tristan@example.com"],
            "tags": ["contact"],
        }
        out = _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER)
        assert "tristan@example.com" in out["aliases"]
        assert out["tags"] == ["contact"]

    def test_drops_are_reported_by_key_and_count(self) -> None:
        # AC3 via the accumulator that the report is built from.
        dropped: dict[str, int] = {}
        canonical = {"uid": "c0ffee01", "name": "Ada Lovelace"}
        absorbed = {
            "uid": "c0ffee02",
            "name": "Ada Lovelace",
            "emails": [self.STRANGER_ADDRESS, "tristan@example.com"],
        }
        _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER, dropped=dropped)
        assert dropped == {"emails": 1}

    def test_nothing_dropped_leaves_the_accumulator_empty(self) -> None:
        dropped: dict[str, int] = {}
        canonical = {"uid": "c0ffee01", "name": "Ada Lovelace"}
        absorbed = {
            "uid": "c0ffee02",
            "name": "Ada Lovelace",
            "emails": [self.STRANGER_ADDRESS],
        }
        _merge_meta(canonical, absorbed, "c0ffee02", owner=OWNER, dropped=dropped)
        assert dropped == {}


class TestOwnerAddressGuardOnTheMergeRun:
    """End-to-end over ``merge_duplicate_persons`` and its report."""

    def _pair(self, cpath: Path, apath: Path) -> DuplicatePair:
        return DuplicatePair(
            canonical_uid="c0ffee01",
            absorbed_uid="c0ffee02",
            match_signal="apollo_id",
            canonical_path=str(cpath),
            absorbed_path=str(apath),
        )

    def test_applied_merge_does_not_write_the_owner_address(
        self, wiki_root: Path
    ) -> None:
        cpath = _write_person(
            wiki_root,
            uid="c0ffee01",
            name="Ada Lovelace", apollo_id="apo-1",
            emails=["ada@lovelace.example"],
        )
        apath = _write_person(
            wiki_root,
            uid="c0ffee02",
            name="Ada Lovelace", apollo_id="apo-1",
            emails=["tristan@example.com"],
        )
        report = merge_duplicate_persons(
            [self._pair(cpath, apath)], apply=True, owner=OWNER
        )
        assert report.merged == 1
        text = cpath.read_text(encoding="utf-8")
        assert "tristan@example.com" not in text
        assert "ada@lovelace.example" in text

    def test_report_carries_key_and_count_but_never_the_address(
        self, wiki_root: Path
    ) -> None:
        # AC3: "count and key, not the address value". The value is the
        # operator's own mailbox — it must not travel in a report that gets
        # printed to a terminal or captured in a log.
        cpath = _write_person(
            wiki_root, uid="c0ffee01", name="Ada Lovelace", apollo_id="apo-1",
            emails=["a@ex.example"],
        )
        apath = _write_person(
            wiki_root,
            uid="c0ffee02",
            name="Ada Lovelace", apollo_id="apo-1",
            emails=["tristan@example.com", "user_tristan@example.com"],
        )
        report = merge_duplicate_persons(
            [self._pair(cpath, apath)], apply=True, owner=OWNER
        )
        assert report.owner_addresses_dropped == {"emails": 1}
        assert "tristan@example.com" not in repr(report)

    def test_dry_run_reports_the_drop_without_writing(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root, uid="c0ffee01", name="Ada Lovelace", apollo_id="apo-1",
            emails=["a@ex.example"],
        )
        apath = _write_person(
            wiki_root, uid="c0ffee02", name="Ada Lovelace", apollo_id="apo-1",
            emails=["tristan@example.com"],
        )
        before = cpath.read_text(encoding="utf-8")
        report = merge_duplicate_persons(
            [self._pair(cpath, apath)], apply=False, owner=OWNER
        )
        assert report.owner_addresses_dropped == {"emails": 1}
        assert cpath.read_text(encoding="utf-8") == before

    def test_clean_run_reports_no_drops(self, wiki_root: Path) -> None:
        cpath = _write_person(
            wiki_root, uid="c0ffee01", name="Ada Lovelace", apollo_id="apo-1",
            emails=["a@ex.example"],
        )
        apath = _write_person(
            wiki_root, uid="c0ffee02", name="Ada Lovelace", apollo_id="apo-1",
            emails=["b@ex.example"],
        )
        report = merge_duplicate_persons(
            [self._pair(cpath, apath)], apply=True, owner=OWNER
        )
        assert report.owner_addresses_dropped == {}

    def test_no_owner_leaves_the_run_unchanged(self, wiki_root: Path) -> None:
        # AC4 at the run level: the default call site is byte-identical.
        cpath = _write_person(
            wiki_root, uid="c0ffee01", name="Ada Lovelace", apollo_id="apo-1",
            emails=["a@ex.example"],
        )
        apath = _write_person(
            wiki_root, uid="c0ffee02", name="Ada Lovelace", apollo_id="apo-1",
            emails=["tristan@example.com"],
        )
        report = merge_duplicate_persons([self._pair(cpath, apath)], apply=True)
        assert report.owner_addresses_dropped == {}
        assert "tristan@example.com" in cpath.read_text(encoding="utf-8")


class TestDedupeApplyCliWiresTheOwner:
    """The guard is only real if the CLI reaches it.

    ``dedupe persons --find`` already resolved the owner (athenaeum#263); the
    ``--apply`` path did not, so an owner-aware merge would have been a
    mechanism nothing could invoke. This test is the wiring, not the
    algorithm — the algorithm is pinned above.
    """

    def _run_apply(self, knowledge_root: Path, pairs_path: Path) -> int:
        import argparse

        from athenaeum._cmd_curate import cmd_dedupe

        args = argparse.Namespace(
            dedupe_target="persons",
            wiki_root=knowledge_root / "wiki",
            knowledge_root=knowledge_root,
            find=False,
            apply=True,
            out=None,
            from_path=pairs_path,
            without_history=True,
            wait=None,
            force=False,
        )
        return cmd_dedupe(args)

    def _setup(self, tmp_path: Path, owner_block: str) -> tuple[Path, Path, Path]:
        knowledge_root = tmp_path / "knowledge"
        wiki = knowledge_root / "wiki"
        wiki.mkdir(parents=True)
        (knowledge_root / "athenaeum.yaml").write_text(owner_block, encoding="utf-8")
        cpath = _write_person(
            wiki, uid="c0ffee01", name="Ada Lovelace", apollo_id="apo-1",
            emails=["ada@lovelace.example"],
        )
        apath = _write_person(
            wiki, uid="c0ffee02", name="Ada Lovelace", apollo_id="apo-1",
            emails=["owner@example.com"],
        )
        pairs_path = tmp_path / "pairs.yaml"
        pairs_path.write_text(
            pairs_to_yaml(
                [
                    DuplicatePair(
                        canonical_uid="c0ffee01",
                        absorbed_uid="c0ffee02",
                        match_signal="apollo_id",
                        canonical_path=str(cpath),
                        absorbed_path=str(apath),
                    )
                ]
            ),
            encoding="utf-8",
        )
        return knowledge_root, cpath, pairs_path

    def test_apply_honors_the_configured_owner_emails(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        knowledge_root, cpath, pairs_path = self._setup(
            tmp_path,
            "owner:\n  uid: a545c038\n  emails:\n    - owner@example.com\n",
        )
        assert self._run_apply(knowledge_root, pairs_path) == 0
        merged = cpath.read_text(encoding="utf-8")
        assert "owner@example.com" not in merged
        assert "ada@lovelace.example" in merged
        out = capsys.readouterr().out
        assert "owner_addresses_dropped[emails]=1" in out
        # Key and count only — never the address itself.
        assert "owner@example.com" not in out

    def test_apply_with_no_owner_configured_is_unchanged(self, tmp_path: Path) -> None:
        knowledge_root, cpath, pairs_path = self._setup(
            tmp_path, "search_backend: fts5\n"
        )
        assert self._run_apply(knowledge_root, pairs_path) == 0
        assert "owner@example.com" in cpath.read_text(encoding="utf-8")


class TestConfigDrivenStrongIdentifierKeys:
    """Issue athenaeum#2472: person-dedupe's strong-identifier field (used to
    MATCH two pages as a HIGH-confidence duplicate pair) and the namespace
    fields coalesced onto the canonical page on merge are both config-driven
    via ``dedupe.strong_identifier_keys``, instead of the hardcoded
    ``apollo_id`` lookup / ``_APOLLO_KEYS`` set that used to live in
    ``dedupe.py``.

    This is a DELIBERATE, PERMANENT configurable default (not a temporary
    flag): unset, it must reproduce today's shipped behaviour exactly via
    the current Apollo fields. The exact field list below is a FIXTURE
    pinning that pre-athenaeum#2472 hardcoded set -- not a reference to the live
    ``_DEFAULT_STRONG_IDENTIFIER_KEYS`` constant -- so a silent drift in
    the shipped default fails this test loudly rather than passing by
    tautology.
    """

    # The exact fields that were hardcoded in `dedupe._APOLLO_KEYS` /
    # `dedupe._load_persons` before athenaeum#2472 -- also the resolver's
    # documented default.
    TODAY_APOLLO_KEYS = (
        "apollo_id",
        "apollo_headline",
        "apollo_location",
        "apollo_employment_history",
        "current_title",
        "current_company",
    )

    # --- resolver ---

    def test_resolver_unset_resolves_to_none(self) -> None:
        # None (not []): unset must stay distinguishable from an explicit
        # empty list, which is the (c) disable case.
        assert resolve_strong_identifier_keys(None) is None
        assert resolve_strong_identifier_keys({}) is None
        assert resolve_strong_identifier_keys({"dedupe": {}}) is None
        assert (
            resolve_strong_identifier_keys({"dedupe": {"strong_identifier_keys": "x"}})
            is None
        )

    def test_resolver_reads_and_cleans_list(self) -> None:
        cfg = {
            "dedupe": {"strong_identifier_keys": ["  crm_a ", "", "crm_b", None]}
        }
        assert resolve_strong_identifier_keys(cfg) == ["crm_a", "crm_b"]

    def test_resolver_explicit_empty_list_is_not_none(self) -> None:
        cfg = {"dedupe": {"strong_identifier_keys": []}}
        result = resolve_strong_identifier_keys(cfg)
        assert result == []
        assert result is not None

    # --- (a) default (no setting) is byte-identical to today ---

    def test_a_no_setting_find_byte_identical_to_todays_apollo_keys(
        self, tmp_path: Path
    ) -> None:
        def _build(root: Path) -> None:
            _write_person(
                root,
                uid="aaaa1111",
                name="Alice Smith",
                apollo_id="apo-1",
                extra={
                    "apollo_headline": "Engineer",
                    "current_title": "SWE",
                    "current_company": "Acme",
                },
            )
            _write_person(root, uid="aaaa2222", name="Alice S.", apollo_id="apo-1")

        root_default = tmp_path / "default" / "wiki"
        root_default.mkdir(parents=True)
        _build(root_default)
        root_explicit = tmp_path / "explicit" / "wiki"
        root_explicit.mkdir(parents=True)
        _build(root_explicit)

        pairs_default = find_duplicate_persons(_wiki_store(root_default))
        pairs_explicit = find_duplicate_persons(
            _wiki_store(root_explicit), strong_identifier_keys=self.TODAY_APOLLO_KEYS
        )
        assert [(p.canonical_uid, p.absorbed_uid, p.match_signal) for p in pairs_default] == [
            (p.canonical_uid, p.absorbed_uid, p.match_signal) for p in pairs_explicit
        ]
        assert pairs_default[0].match_signal == "apollo_id"

    def test_a_no_setting_merge_byte_identical_to_todays_apollo_keys(
        self, tmp_path: Path
    ) -> None:
        def _build(root: Path) -> tuple[Path, Path]:
            c = _write_person(
                root,
                uid="bbbb1111",
                name="Bob Jones",
                apollo_id="apo-2",
                extra={"apollo_headline": "Director"},
            )
            a = _write_person(
                root,
                uid="bbbb2222",
                name="Bob J.",
                apollo_id="apo-2",
                extra={"current_company": "Globex"},
            )
            return c, a

        root_default = tmp_path / "default" / "wiki"
        root_default.mkdir(parents=True)
        c_default, a_default = _build(root_default)
        root_explicit = tmp_path / "explicit" / "wiki"
        root_explicit.mkdir(parents=True)
        c_explicit, a_explicit = _build(root_explicit)

        pair = DuplicatePair(
            canonical_uid="bbbb1111",
            absorbed_uid="bbbb2222",
            match_signal="apollo_id",
            canonical_path=str(c_default),
            absorbed_path=str(a_default),
        )
        merge_duplicate_persons([pair], apply=True, store=_wiki_store(root_default))

        pair_explicit = DuplicatePair(
            canonical_uid="bbbb1111",
            absorbed_uid="bbbb2222",
            match_signal="apollo_id",
            canonical_path=str(c_explicit),
            absorbed_path=str(a_explicit),
        )
        merge_duplicate_persons(
            [pair_explicit],
            apply=True,
            store=_wiki_store(root_explicit),
            strong_identifier_keys=self.TODAY_APOLLO_KEYS,
        )

        default_text = c_default.read_text(encoding="utf-8")
        explicit_text = c_explicit.read_text(encoding="utf-8")
        assert default_text == explicit_text
        assert "current_company: Globex" in default_text

    # --- (b) an invented field matches; apollo_id alone does not ---

    def test_b_invented_field_matches_apollo_alone_does_not(
        self, wiki_root: Path
    ) -> None:
        # Fails on today's code: before athenaeum#2472, `strong_identifier_keys`
        # is not a parameter `find_duplicate_persons` accepts at all, and the
        # matching signal is unconditionally the hardcoded `apollo_id` field.
        _write_person(
            wiki_root, uid="cccc1111", name="Carl A", extra={"crm_contact_id": "crm-9"}
        )
        _write_person(
            wiki_root, uid="cccc2222", name="Carl B", extra={"crm_contact_id": "crm-9"}
        )
        _write_person(wiki_root, uid="dddd1111", name="Dana A", apollo_id="apo-z")
        _write_person(wiki_root, uid="dddd2222", name="Dana B", apollo_id="apo-z")

        pairs = find_duplicate_persons(
            _wiki_store(wiki_root), strong_identifier_keys=["crm_contact_id"]
        )
        matched = {frozenset((p.canonical_uid, p.absorbed_uid)) for p in pairs}
        assert frozenset(("cccc1111", "cccc2222")) in matched
        assert frozenset(("dddd1111", "dddd2222")) not in matched
        crm_pair = next(
            p
            for p in pairs
            if frozenset((p.canonical_uid, p.absorbed_uid))
            == frozenset(("cccc1111", "cccc2222"))
        )
        assert crm_pair.match_signal == "crm_contact_id"

    def test_b_invented_field_coalesces_apollo_fields_do_not(self) -> None:
        canonical = {"crm_contact_id": "crm-1", "name": "Ada Lovelace"}
        absorbed = {
            "crm_contact_id": "crm-1",
            "apollo_headline": "Should not carry",
            "name": "Ada Lovelace",
        }
        out = _merge_meta(
            canonical, absorbed, "abs-uid", strong_identifier_keys=["crm_contact_id"]
        )
        assert "apollo_headline" not in out

    # --- (c) an empty list disables vendor strong identifiers without error ---

    def test_c_empty_list_disables_matching_without_error(
        self, wiki_root: Path
    ) -> None:
        _write_person(wiki_root, uid="eeee1111", name="Eve Alpha", apollo_id="apo-same")
        _write_person(wiki_root, uid="eeee2222", name="Eve Beta", apollo_id="apo-same")
        pairs = find_duplicate_persons(_wiki_store(wiki_root), strong_identifier_keys=[])
        assert pairs == []

    def test_c_empty_list_disables_merge_coalesce_without_error(self) -> None:
        canonical = {"apollo_id": "apo-1", "name": "Ada Lovelace"}
        absorbed = {
            "apollo_id": "apo-1",
            "apollo_headline": "Headline",
            "current_company": "Acme",
            "name": "Ada Lovelace",
        }
        out = _merge_meta(canonical, absorbed, "abs-uid", strong_identifier_keys=[])
        assert "apollo_headline" not in out
        assert "current_company" not in out


class TestDedupeCliWiresTheStrongIdentifierKeys:
    """Issue athenaeum#2472: the CONFIGURED fields must reach the engine.

    Exactly the shape of :class:`TestDedupeApplyCliWiresTheOwner` above, and
    for the same reason it exists: ``dedupe.strong_identifier_keys`` is a
    real deployment knob only if ``athenaeum curate dedupe`` resolves it and
    passes it down. A resolver nothing calls is a setting an operator can
    write in ``athenaeum.yaml`` and watch do nothing — the mechanism-without-
    wiring defect issue athenaeum#1739 fixed for the owner guard.

    These are wiring tests, not algorithm tests; the matching and coalescing
    behaviour is pinned by :class:`TestConfigDrivenStrongIdentifierKeys`.
    """

    def _wiki(self, tmp_path: Path, config_text: str) -> tuple[Path, Path]:
        knowledge_root = tmp_path / "knowledge"
        wiki = knowledge_root / "wiki"
        wiki.mkdir(parents=True)
        (knowledge_root / "athenaeum.yaml").write_text(config_text, encoding="utf-8")
        return knowledge_root, wiki

    def _run_find(self, knowledge_root: Path, out: Path) -> int:
        import argparse

        from athenaeum._cmd_curate import cmd_dedupe

        return cmd_dedupe(
            argparse.Namespace(
                dedupe_target="persons",
                wiki_root=knowledge_root / "wiki",
                knowledge_root=knowledge_root,
                find=True,
                apply=False,
                out=out,
                from_path=None,
                wait=None,
                force=False,
            )
        )

    def test_find_honours_an_invented_configured_field(self, tmp_path: Path) -> None:
        """Two pages sharing only ``crm_contact_id`` are a pair once configured."""
        knowledge_root, wiki = self._wiki(
            tmp_path,
            "dedupe:\n  strong_identifier_keys:\n    - crm_contact_id\n",
        )
        _write_person(
            wiki,
            uid="c0ffee01",
            name="Ada Example",
            emails=["ada@example.invalid"],
            extra={"crm_contact_id": "CRM-1"},
        )
        _write_person(
            wiki,
            uid="c0ffee02",
            name="Grace Example",
            emails=["grace@example.invalid"],
            extra={"crm_contact_id": "CRM-1"},
        )
        out = tmp_path / "pairs.yaml"
        assert self._run_find(knowledge_root, out) == 0
        assert "c0ffee01" in out.read_text(encoding="utf-8")

    def test_find_with_the_same_pages_and_no_setting_finds_nothing(
        self, tmp_path: Path
    ) -> None:
        """The negative control: without the setting, the CLI must NOT match.

        Without this, the test above would pass just as well on code that
        ignored the config and matched on every shared field.
        """
        knowledge_root, wiki = self._wiki(tmp_path, "search_backend: fts5\n")
        _write_person(
            wiki,
            uid="c0ffee01",
            name="Ada Example",
            emails=["ada@example.invalid"],
            extra={"crm_contact_id": "CRM-1"},
        )
        _write_person(
            wiki,
            uid="c0ffee02",
            name="Grace Example",
            emails=["grace@example.invalid"],
            extra={"crm_contact_id": "CRM-1"},
        )
        out = tmp_path / "pairs.yaml"
        assert self._run_find(knowledge_root, out) == 0
        assert "c0ffee01" not in out.read_text(encoding="utf-8")
