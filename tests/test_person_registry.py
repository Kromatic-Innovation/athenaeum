# SPDX-License-Identifier: Apache-2.0
"""Tests for the consult-only person registry (issue athenaeum#1183).

Covers the acceptance criteria that remain live. Two of the original four
have since been withdrawn by operator ruling, both under athenaeum#1597 AC1:

- AC4 (the never-a-tier-3-LLM-rewrite guard, ``PersonNeverLLMRewriteError`` /
  ``_refuse_person_rewrite`` in ``athenaeum.tiers``) was withdrawn on
  athenaeum#1600 ("LLMs ... should be rewriting everything.") and removed.
- AC1 (``type: person`` pages withheld from
  :class:`~athenaeum.models.EntityIndex`'s raw-text MATCHING surface) was
  ALSO withdrawn, on the follow-on measurement that this withholding left a
  raw mention of an already-known person with no path back to their
  existing page once the tier-0 registry consult also missed it — minting a
  second page instead, the exact defect a separate operator ruling names.
  See :data:`athenaeum.models.DEMOTED_NAME_MATCH_TYPES`'s historical-note
  comment. ``TestAC1EntityIndexPersonMatchingRestored`` below now pins the
  OPPOSITE of the original AC1 invariant.

1. Every name/uid-ADDRESSED lookup keeps finding a ``type: person`` page
   exactly as it always has, unaffected by either withdrawal.
2. :func:`~athenaeum.identity_resolution.resolve_person_mention` resolves a
   person mention via the registry when the entity index has no entry for
   it. Issue athenaeum#1866 removed the deterministic attribution write that
   used to follow (``athenaeum.intake.attribute_person_observation``): a
   resolved mention now becomes a bounded HINT passed to the tier-2
   classifier, which decides whether the file actually asserts anything
   about that person; a claim it affirms is then verified (and written) by
   ``tiers.tier3_merge``, never by tier 0 directly.
3. :func:`~athenaeum.intake.tier0_passthrough` /
   :func:`~athenaeum.librarian.tier0_handle_upsert` apply structured field
   updates to a registry person record with ZERO LLM provider calls — this
   is a SEPARATE tier-0 path (structured, frontmatter-driven field updates,
   never free-text) and is unaffected by athenaeum#1866.

``TestProductionRoundTrip`` drives an ordinary free-text raw file mentioning
an EXISTING ``type: person`` page through the real ``athenaeum.librarian.run()``
dispatch cascade (not just ``process_one`` directly) and proves the mention
reaches tier 2 as a hint, and the classifier-affirmed claim is captured
durably on the existing page with a source citation.

All fixtures are synthetic — no client data lives in this public repo.
"""

from __future__ import annotations

import json
import logging
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from athenaeum.identity_resolution import resolve_person_mention
from athenaeum.intake import tier0_passthrough
from athenaeum.librarian import process_one, tier0_handle_upsert
from athenaeum.models import RawFile
from athenaeum.person_registry import PersonRegistry
from athenaeum.tiers import tier1_programmatic_match
from tests.store_support import wiki_index, wiki_store

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


_OPENER: list = []


@pytest.fixture(autouse=True)
def _store_opener(open_test_store):
    """Make the fixture's opener reachable from ``_store_of`` (and close its stores at teardown)."""
    _OPENER[:] = [open_test_store]
    try:
        yield
    finally:
        _OPENER.clear()


def _store_of(root: Path) -> Any:
    """A real store over *root*, opened once per root and closed at teardown."""
    return _OPENER[0](root)


def _write_person(
    root: Path,
    *,
    uid: str,
    name: str,
    extra_fm: str = "",
    body: str = "Body.\n",
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    filename = f"{uid}-{name.lower().replace(' ', '-')}.md"
    path = root / filename
    path.write_text(
        f"---\nuid: {uid}\ntype: person\nname: {name}\n{extra_fm}---\n\n# {name}\n\n{body}",
        encoding="utf-8",
    )
    return path


def _write_company(root: Path, *, uid: str, name: str) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    filename = f"{uid}-{name.lower().replace(' ', '-')}.md"
    path = root / filename
    path.write_text(
        f"---\nuid: {uid}\ntype: company\nname: {name}\n---\n\n# {name}\n\nBody.\n",
        encoding="utf-8",
    )
    return path


def _make_raw(content: str, path: Path | None = None, *, content_reader) -> RawFile:
    return RawFile(
        path=path or Path("/tmp/fake/sessions/20240407T120000Z-aabb0011.md"),
        source="sessions",
        timestamp="20240407T120000Z",
        uuid8="aabb0011",
        _content=content,
        reader=content_reader,
    )


class _FakeClient:
    """Records every ``messages.create`` call for a zero-calls assertion."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.messages = self

    def create(self, **kwargs: object) -> object:
        self.calls.append(kwargs)
        response = MagicMock()
        response.content = [MagicMock(text="# Should Not Reach Here\n\nbody.")]
        response.stop_reason = "end_turn"
        return response


# ---------------------------------------------------------------------------
# AC1 — entity-index MATCHING surface (person demotion REMOVED, athenaeum#1597
# AC1 follow-on)
#
# This class used to pin the athenaeum#1183 demotion (`type: person` withheld
# from `EntityIndex.items()`, so `tier1_programmatic_match` could never match
# one). That demotion is REMOVED: a duplicate-entity-page measurement against
# the live corpus (athenaeum#1597's PR body) found real cases of a person
# already having a wiki page under a name/alias variant that only tier1
# (not just the tier-0 registry consult) could plausibly have matched, and a
# separate binding operator ruling names a second entity page as THE defect
# to avoid. These tests now pin the OPPOSITE invariant: tier1 CAN match a
# `type: person` entry again. See :data:`athenaeum.models.DEMOTED_NAME_MATCH_TYPES`'s
# historical-note comment for the full removal rationale, and the PR body's
# "Duplicate entity pages" section for why restoring this alone does not
# fully close the gap on today's corpus (the tier-0 registry consult already
# matches everything tier1 could on an unmigrated corpus, and both share the
# same literal-substring-match limitation).
# ---------------------------------------------------------------------------


class TestAC1EntityIndexPersonMatchingRestored:
    def test_tier1_can_match_a_person_name_again(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        _write_person(wiki, uid="person1a", name="Alice Zhang")
        index = wiki_index(wiki, reader=content_reader)

        raw = _make_raw("Had coffee with Alice Zhang yesterday.", content_reader=content_reader)
        matched = tier1_programmatic_match(raw, index)
        assert "alice zhang" in {n for n, _, _ in matched}

    def test_items_includes_person_alongside_a_sibling_type(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        _write_person(wiki, uid="person1a", name="Alice Zhang")
        _write_company(wiki, uid="company1", name="Widget Traders")
        index = wiki_index(wiki, reader=content_reader)

        keys = dict(index.items())
        assert "alice zhang" in keys
        assert keys["alice zhang"].type == "person"
        assert "widget traders" in keys

    def test_lookup_still_finds_a_person_by_name(self, tmp_path: Path, content_reader) -> None:
        """Backward compat: a structured, name-ADDRESSED lookup (as opposed
        to raw-text MATCHING) is unaffected — this is what
        athenaeum.corrections.resolve_target and tier3's create-name
        collision check rely on."""
        wiki = tmp_path / "wiki"
        _write_person(wiki, uid="person1a", name="Alice Zhang")
        index = wiki_index(wiki, reader=content_reader)

        hit = index.lookup("Alice Zhang")
        assert hit is not None
        assert hit.type == "person"

    def test_get_by_uid_still_finds_a_person_page(self, tmp_path: Path, content_reader) -> None:
        wiki = tmp_path / "wiki"
        page = _write_person(wiki, uid="person1a", name="Alice Zhang")
        index = wiki_index(wiki, reader=content_reader)
        assert index.get_by_uid("person1a") == page


# ---------------------------------------------------------------------------
# AC2 — intake consult + attribution
# ---------------------------------------------------------------------------


class TestAC2RegistryConsult:
    def test_resolve_person_mention_finds_a_relocated_person_via_registry(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Simulates the post-athenaeum#1247 shape: the person page lives
        OUTSIDE wiki_root (entity_index has no entry for it at all), while
        the person registry — pointed at the relocated root — still
        resolves the mention."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        registry_root = tmp_path / "registry"
        _write_person(registry_root, uid="person1a", name="Alice Zhang")

        index = wiki_index(wiki, reader=content_reader)  # empty — person page not here
        registry = PersonRegistry(registry_root)

        entry = resolve_person_mention(
            "Alice Zhang", store=_store_of(tmp_path), entity_index=index, registry=registry
        )
        assert entry is not None
        assert entry.uid == "person1a"

    def test_resolve_person_mention_engages_on_an_unmigrated_corpus(
        self, tmp_path: Path, content_reader
    ) -> None:
        """On an UNMIGRATED corpus the person page still lives under
        wiki_root, so entity_index.lookup ALSO finds it (AC1's backward
        compat) -- that is the ORDINARY case, not a reason to defer. Only a
        hit belonging to a DIFFERENT (non-person) entity should defer; a
        person-typed hit must not shadow the registry consult, or it would
        never engage on today's corpus at all."""
        wiki = tmp_path / "wiki"
        _write_person(wiki, uid="person1a", name="Alice Zhang")
        index = wiki_index(wiki, reader=content_reader)
        registry = PersonRegistry(wiki)

        entry = resolve_person_mention(
            "Alice Zhang", store=_store_of(tmp_path), entity_index=index, registry=registry
        )
        assert entry is not None
        assert entry.uid == "person1a"

    def test_resolve_person_mention_defers_to_a_same_named_non_person_entity(
        self, tmp_path: Path, content_reader
    ) -> None:
        """A genuine collision -- a differently-typed page sharing the same
        name -- is authoritative; the person registry must not silently
        shadow it."""
        wiki = tmp_path / "wiki"
        _write_company(wiki, uid="company1", name="Alice Zhang")
        registry_root = tmp_path / "registry"
        _write_person(registry_root, uid="person1a", name="Alice Zhang")
        index = wiki_index(wiki, reader=content_reader)
        registry = PersonRegistry(registry_root)

        entry = resolve_person_mention(
            "Alice Zhang", store=_store_of(tmp_path), entity_index=index, registry=registry
        )
        assert entry is None

    def test_resolve_person_mention_none_when_nobody_matches(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        registry = PersonRegistry(tmp_path / "registry")
        entry = resolve_person_mention(
            "Nobody At All", store=_store_of(tmp_path), entity_index=index, registry=registry
        )
        assert entry is None


# ---------------------------------------------------------------------------
# AC3 — tier-0 structured field updates, LLM-free
# ---------------------------------------------------------------------------


class TestAC3TierZeroNoLLM:
    def test_tier0_passthrough_creates_new_person_in_the_registry(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        registry_root = tmp_path / "registry"
        index = wiki_index(wiki, reader=content_reader)
        registry = PersonRegistry(registry_root)

        raw = _make_raw(
            "---\nuid: person1a\ntype: person\nname: Alice Zhang\n---\n\n"
            "# Alice Zhang\n\nProduct lead.\n",
            content_reader=content_reader,
        )

        wiki_res = _OPENER[0].for_directory(wiki)
        entity = tier0_passthrough(
            raw,
            index,
            wiki_res.store,
            ["person"],
            person_registry=registry,
            location=wiki_res.location,
        )
        assert entity is not None
        assert entity.type == "person"

        # Landed under the registry root, NOT wiki_root.
        assert not (wiki / "person1a-alice-zhang.md").exists()
        assert (registry_root / "person1a-alice-zhang.md").exists()

        # Registered into the PERSON registry, never the general entity index.
        assert registry.get_by_uid("person1a") is not None
        assert index.get_by_uid("person1a") is None
        assert index.lookup("Alice Zhang") is None

    def test_tier0_passthrough_new_person_alias_resolvable_same_run(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Regression for a Sentry review finding on this PR: a NEW person
        created with aliases must be alias-resolvable in the SAME run's
        in-memory registry, not only after a later run rebuilds it from
        disk (PersonRegistry.register() previously indexed only the
        primary name)."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        registry_root = tmp_path / "registry"
        index = wiki_index(wiki, reader=content_reader)
        registry = PersonRegistry(registry_root)

        raw = _make_raw(
            "---\nuid: person1a\ntype: person\nname: Alice Zhang\n"
            "aliases:\n  - AZ\n  - Ali\n---\n\n# Alice Zhang\n\nProduct lead.\n",
            content_reader=content_reader,
        )
        wiki_res = _OPENER[0].for_directory(wiki)
        entity = tier0_passthrough(
            raw,
            index,
            wiki_res.store,
            ["person"],
            person_registry=registry,
            location=wiki_res.location,
        )
        assert entity is not None

        # Same in-memory registry object, no reload from disk -- proves the
        # register() call itself indexed the aliases, not a later _load().
        assert registry.lookup("AZ") is not None
        assert registry.lookup("AZ").uid == "person1a"
        assert registry.lookup("Ali") is not None

    def test_tier0_passthrough_default_unwired_is_byte_identical(
        self, tmp_path: Path, content_reader
    ) -> None:
        """person_registry=None (every pre-athenaeum#1183 caller) keeps a
        `type: person` raw on the ORIGINAL wiki_root/index path."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        index = wiki_index(wiki, reader=content_reader)
        raw = _make_raw(
            "---\nuid: person1a\ntype: person\nname: Alice Zhang\n---\n\n"
            "# Alice Zhang\n\nProduct lead.\n",
            content_reader=content_reader,
        )
        wiki_res = _OPENER[0].for_directory(wiki)
        entity = tier0_passthrough(
            raw,
            index,
            wiki_res.store,
            ["person"],
            location=wiki_res.location,
        )
        assert entity is not None
        assert (wiki / "person1a-alice-zhang.md").exists()
        assert index.get_by_uid("person1a") is not None

    def test_tier0_handle_upsert_applies_field_update_to_registry_record(
        self, tmp_path: Path, content_reader
    ) -> None:
        wiki = tmp_path / "wiki"
        registry_root = tmp_path / "registry"
        page = _write_person(
            registry_root, uid="person1a", name="Alice Zhang", extra_fm="linkedin_url: ''\n"
        )
        registry = PersonRegistry(registry_root)
        index = wiki_index(wiki, reader=content_reader)

        raw = _make_raw(
            "---\nuid: person1a\ntype: person\nname: Alice Zhang\n"
            "linkedin_url: https://linkedin.com/in/alicezhang\n---\n\n# Alice Zhang\n\nseed\n",
            content_reader=content_reader,
        )

        out = tier0_handle_upsert(
            raw, index, _store_of(wiki.parent), ["person"], person_registry=registry
        )
        assert out is not None
        entity, changed = out
        assert changed is True
        assert entity.uid == "person1a"
        text = page.read_text(encoding="utf-8")
        assert "linkedin.com/in/alicezhang" in text
        assert "Body." in text  # body untouched, not flattened into prose

    def test_tier0_handle_upsert_uidless_resolves_via_registry_not_index(
        self, tmp_path: Path, content_reader
    ) -> None:
        """The name/alias fallback (no uid declared in the seed) resolves
        against the registry when one is supplied — index alone (scoped to
        an empty wiki_root here) would find nothing."""
        wiki = tmp_path / "wiki"
        registry_root = tmp_path / "registry"
        page = _write_person(registry_root, uid="person1a", name="Alice Zhang")
        registry = PersonRegistry(registry_root)
        index = wiki_index(
            wiki, reader=content_reader
        )  # empty — proves resolution came via registry

        raw = _make_raw(
            "---\ntype: person\nname: Alice Zhang\n"
            "linkedin_url: https://linkedin.com/in/alicezhang\n---\n\n# seed\n",
            content_reader=content_reader,
        )
        out = tier0_handle_upsert(
            raw, index, _store_of(wiki.parent), ["person"], person_registry=registry
        )
        assert out is not None
        entity, changed = out
        assert changed is True
        assert entity.uid == "person1a"
        assert "linkedin.com/in/alicezhang" in page.read_text(encoding="utf-8")

    def test_process_one_creates_new_person_via_registry_zero_provider_calls(
        self, tmp_path: Path, content_reader
    ) -> None:
        """End-to-end through process_one (the real dispatch cascade): a
        brand-new `type: person` raw is created via the registry-routed
        tier0_passthrough branch, and the LLM client — reachable, but
        threaded only for tier2/tier3 — is NEVER called."""
        wiki = tmp_path / "wiki"
        wiki.mkdir()
        registry_root = tmp_path / "registry"
        index = wiki_index(wiki, reader=content_reader)
        registry = PersonRegistry(registry_root)

        raw_dir = tmp_path / "raw" / "contact-wiki"
        raw_dir.mkdir(parents=True)
        raw_path = raw_dir / "seed.md"
        raw_path.write_text(
            "---\nuid: person1a\ntype: person\nname: Alice Zhang\n---\n\n"
            "# Alice Zhang\n\nProduct lead.\n",
            encoding="utf-8",
        )
        raw = RawFile(
            path=raw_path, source="contact-wiki", timestamp="", uuid8="", reader=content_reader
        )

        client = _FakeClient()
        process_one(
            raw,
            index,
            wiki_store(wiki),
            client,
            ["person"],
            [],
            ["internal"],
            person_registry=registry,
        )

        assert client.calls == []
        assert registry.get_by_uid("person1a") is not None
        assert index.get_by_uid("person1a") is None

    def test_process_one_updates_existing_person_via_registry_zero_provider_calls(
        self, tmp_path: Path, content_reader
    ) -> None:
        """Same end-to-end proof for the UPDATE (tier0_handle_upsert)
        branch: a structured field-update seed for an EXISTING person
        record never reaches the client either."""
        wiki = tmp_path / "wiki"
        registry_root = tmp_path / "registry"
        page = _write_person(
            registry_root, uid="person1a", name="Alice Zhang", extra_fm="linkedin_url: ''\n"
        )
        registry = PersonRegistry(registry_root)
        index = wiki_index(wiki, reader=content_reader)

        raw_dir = tmp_path / "raw" / "contact-wiki"
        raw_dir.mkdir(parents=True)
        raw_path = raw_dir / "seed.md"
        raw_path.write_text(
            "---\nuid: person1a\ntype: person\nname: Alice Zhang\n"
            "linkedin_url: https://linkedin.com/in/alicezhang\n---\n\n# Alice Zhang\n\nseed\n",
            encoding="utf-8",
        )
        raw = RawFile(
            path=raw_path, source="contact-wiki", timestamp="", uuid8="", reader=content_reader
        )

        client = _FakeClient()
        process_one(
            raw,
            index,
            wiki_store(wiki),
            client,
            ["person"],
            [],
            ["internal"],
            person_registry=registry,
        )

        assert client.calls == []
        assert "linkedin.com/in/alicezhang" in page.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Production round-trip — the real dispatch cascade, not process_one directly
# ---------------------------------------------------------------------------


class TestProductionRoundTrip:
    """An ordinary free-text raw file mentioning an EXISTING `type: person`
    page, driven through the real `athenaeum.librarian.run()` pipeline
    (issue athenaeum#1183 AC2/AC3, required before merge per Occam).

    Before `resolve_person_mention` was wired into `process_one`'s dispatch
    cascade, this exact scenario was broken: `EntityIndex.items()` withholds
    `type: person` (AC1), so `tier1_programmatic_match` never matches the
    mention; tier2 then classifies it as a NEW entity (no `existing_uid`);
    nothing captured the observation against the existing page -- the
    observation is lost forever and the file is stuck on this corpus
    permanently. This class proves that no longer happens.

    Issue athenaeum#1866: the mention no longer short-circuits tier 0 into a
    deterministic, LLM-free attribution write. It becomes a HINT candidate
    tier 2 classifies (a `candidate_uid` response item) and tier 3 verifies
    before writing -- so this test now drives BOTH LLM calls with canned
    responses and asserts the reasoning tiers actually ran, not that they
    were skipped.
    """

    def _seed_knowledge_root(self, tmp_path: Path) -> Path:
        root = tmp_path / "knowledge"
        root.mkdir()

        wiki = root / "wiki"
        (wiki / "_schema").mkdir(parents=True)
        (wiki / "_schema" / "types.md").write_text(
            "# Types\n\n| Type |\n|------|\n| person |\n| company |\n"
        )
        (wiki / "_schema" / "tags.md").write_text(
            "# Tags\n\n| Tag |\n|-----|\n| active |\n"
        )
        (wiki / "_schema" / "access-levels.md").write_text(
            "# Access\n\n| Level |\n|-------|\n| internal |\n"
        )

        # An EXISTING person page -- the on-disk shape an UNMIGRATED corpus
        # has today: still physically under wiki/, same as every other
        # entity page, exactly what athenaeum#1183 does NOT change.
        #
        # `last_audited` stamped to "now" (computed at fixture-build time,
        # never a hardcoded literal -- a stale hardcoded stamp would drift
        # out of the audit-on-touch freshness window and start costing a
        # real, unmocked third LLM call) so `librarian.RunContext
        # .build_audit_hook`'s pre-merge re-audit (issue athenaeum#1627)
        # skips this page as fresh rather than spending a THIRD
        # `messages.create` call this test's two-item mock doesn't supply.
        _write_person(
            wiki,
            uid="person1a",
            name="Alice Zhang",
            # Quoted: an unquoted ISO-8601-shaped scalar is auto-typed to a
            # YAML `!!timestamp` (a real `datetime`) by the frontmatter
            # loader, which `_is_fresh` rejects outright (`isinstance(raw,
            # str)`) -- silently defeating the freshness skip this comment
            # exists to trigger.
            extra_fm=(
                'last_audited: "'
                f"{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\"\n"
            ),
            body="# Alice Zhang\n\n## Notes\n\n- 2026-01-01: Joined as product lead.\n",
        )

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

        # Dropped post-commit so it is an uncommitted change when run() takes
        # its pre-processing snapshot -- ordinary, unstructured free-text
        # prose (no frontmatter at all), mentioning the EXISTING person by
        # name. This is the shape that broke before this fix.
        (sessions / "20240410T120000Z-aabbccdd.md").write_text(
            "Caught up with Alice Zhang today -- she's now running the "
            "platform team and shipped the new onboarding flow.\n"
        )
        return root

    def test_ordinary_mention_of_existing_person_reaches_tier2_and_merges(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        import anthropic as anthropic_mod

        from athenaeum import search
        from athenaeum.librarian import run

        # A stub embedder: the run embeds page names, and the real model is a
        # download (athenaeum#4190).
        monkeypatch.setattr(search, "_EF", lambda texts: [[1.0, float(len(x))] for x in texts])
        monkeypatch.setattr(search, "_EF_LOADED", True)
        root = self._seed_knowledge_root(tmp_path)
        person_page = root / "wiki" / "person1a-alice-zhang.md"
        before = person_page.read_text(encoding="utf-8")

        # Issue athenaeum#1866: the mention is now a HINT candidate, not a
        # whole-file claim -- tier 2 sees it and must AFFIRM a claim via a
        # `candidate_uid` response item before anything reaches the page.
        classify_response = MagicMock()
        classify_response.content = [
            MagicMock(
                text=json.dumps(
                    [
                        {
                            "candidate_uid": "person1a",
                            "observations": (
                                "She's now running the platform team and "
                                "shipped the new onboarding flow."
                            ),
                        }
                    ]
                )
            )
        ]
        classify_response.stop_reason = "end_turn"

        # tier3_merge's patch-mode verify call: affirms the claim with a
        # real anchored edit op (see `tiers.apply_merge_ops`).
        merge_response = MagicMock()
        merge_response.content = [
            MagicMock(
                text=json.dumps(
                    {
                        "ops": [
                            {
                                "op": "append_section",
                                "text": (
                                    "- She's now running the platform team "
                                    "and shipped the new onboarding flow. "
                                    "(source: sessions/20240410T120000Z-"
                                    "aabbccdd)"
                                ),
                            }
                        ],
                        "adds_new_claim": True,
                    }
                )
            )
        ]
        merge_response.stop_reason = "end_turn"

        mock_client = MagicMock()
        mock_client.messages.create.side_effect = [classify_response, merge_response]
        monkeypatch.setattr(anthropic_mod, "Anthropic", lambda **kwargs: mock_client)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")
        caplog.set_level(logging.INFO, logger="athenaeum")

        exit_code = run(
            raw_store=root / "raw",
            wiki_store=root / "wiki",
            store=root,
            max_api_calls=10,
        )

        # (b) the mention REACHED tier 2 -- no longer a zero-provider-call
        # short-circuit (the whole point of athenaeum#1866).
        assert mock_client.messages.create.call_count == 2

        # (a) the classifier-affirmed claim landed on the EXISTING page,
        # with the prior note not clobbered.
        after = person_page.read_text(encoding="utf-8")
        assert after != before
        assert "platform team" in after
        assert "Joined as product lead" in after  # prior note not clobbered

        # (c) PersonNeverLLMRewriteError did not fire, and the file did not
        # land on the failed-files / stuck-file ledger.
        assert exit_code == 0
        joined_log = "\n".join(rec.message for rec in caplog.records)
        assert "PersonNeverLLMRewriteError" not in joined_log
        assert "entity-file-failure" not in joined_log
        assert "Failed files" not in joined_log
        stuck_ledger = root / "wiki" / "_stuck_files.json"
        if stuck_ledger.exists():
            assert "20240410T120000Z-aabbccdd" not in stuck_ledger.read_text(
                encoding="utf-8"
            )

        # The raw file was consumed (retire-on-success semantics), not left
        # to be reprocessed identically forever.
        assert not (root / "raw" / "sessions" / "20240410T120000Z-aabbccdd.md").exists()
