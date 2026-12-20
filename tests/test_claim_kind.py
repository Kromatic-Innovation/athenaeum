# SPDX-License-Identifier: Apache-2.0
"""Tests for the intake-time claim-kind classifier (issue athenaeum#327).

Covers:
- ``classify_claim_kind`` with a stubbed LLM returns a valid kind.
- Fail-open: no client, malformed JSON, and out-of-vocabulary labels all
  return ``""`` (unclassified).
- ``stamp_claim_kind`` writes the label into frontmatter, is idempotent, and
  never re-classifies an already-classified file.
- tier0 passthrough round-trips a ``claim_kind`` frontmatter key byte-for-byte.
- ``parse_claim_kind`` fail-open on absent / invalid values.

No network: every "client" is a :class:`unittest.mock.MagicMock` mirroring the
Anthropic SDK shape.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from athenaeum import storage
from athenaeum.claim_kind import classify_claim_kind, stamp_claim_kind
from athenaeum.librarian import tier0_passthrough
from athenaeum.models import (
    parse_claim_kind,
    parse_frontmatter,
)
from athenaeum.storage import load_entity_index


def _client(payload_text: str) -> MagicMock:
    client = MagicMock()
    response = MagicMock()
    response.content = [MagicMock(text=payload_text)]
    response.usage = MagicMock(
        input_tokens=1,
        output_tokens=1,
        cache_creation_input_tokens=0,
        cache_read_input_tokens=0,
    )
    client.messages.create.return_value = response
    return client


# ---------------------------------------------------------------------------
# classify_claim_kind
# ---------------------------------------------------------------------------


class TestClassifyClaimKind:
    def test_valid_opinion_label(self) -> None:
        client = _client('{"claim_kind": "opinion"}')
        assert classify_claim_kind("Tabs are better than spaces.", client) == "opinion"

    def test_valid_fact_label(self) -> None:
        client = _client('prose... {"claim_kind": "fact"} trailing')
        assert classify_claim_kind("The develop tip is abc123.", client) == "fact"

    def test_no_client_is_unclassified(self) -> None:
        assert classify_claim_kind("anything", None) == ""

    def test_out_of_vocabulary_label_fails_open(self) -> None:
        client = _client('{"claim_kind": "vibe"}')
        assert classify_claim_kind("something", client) == ""

    def test_malformed_json_fails_open(self) -> None:
        client = _client("I think this is an opinion, no JSON here.")
        assert classify_claim_kind("something", client) == ""

    def test_api_error_fails_open(self) -> None:
        client = MagicMock()
        client.messages.create.side_effect = RuntimeError("boom")
        assert classify_claim_kind("something", client) == ""

    def test_transient_giveup_fails_open(self, monkeypatch) -> None:
        # Issue athenaeum#569 (H6): classify_claim_kind is now wrapped in with_retry; a
        # transient give-up still fails open to "" (unclassified) — the retry
        # only buys resilience, it does not change the fail-open contract.
        from athenaeum._retry import TransientAPIError

        def _giveup(_call, **_kw):
            raise TransientAPIError(5, RuntimeError("429 x5"))

        monkeypatch.setattr("athenaeum.claim_kind.with_retry", _giveup)
        assert classify_claim_kind("something", MagicMock()) == ""

    def test_empty_body_no_call(self) -> None:
        client = _client('{"claim_kind": "opinion"}')
        assert classify_claim_kind("", client) == ""
        client.messages.create.assert_not_called()


# ---------------------------------------------------------------------------
# stamp_claim_kind
# ---------------------------------------------------------------------------


def _write(tmp_path: Path, body: str, *, frontmatter: str = "") -> Path:
    path = tmp_path / "feedback_probe.md"
    fm = f"---\n{frontmatter}---\n" if frontmatter else ""
    path.write_text(fm + body + "\n", encoding="utf-8")
    return path


class TestStampClaimKind:
    def test_stamps_absent_claim_kind(self, tmp_path: Path) -> None:
        path = _write(tmp_path, "The onboarding flow feels clunky.")
        client = _client('{"claim_kind": "opinion"}')
        kind = stamp_claim_kind(path, client)
        assert kind == "opinion"
        meta, _ = parse_frontmatter(path.read_text())
        assert meta.get("claim_kind") == "opinion"

    def test_idempotent_no_reclassify(self, tmp_path: Path) -> None:
        path = _write(
            tmp_path,
            "Tabs beat spaces.",
            frontmatter="claim_kind: opinion\n",
        )
        client = _client('{"claim_kind": "fact"}')  # would change it if it ran
        kind = stamp_claim_kind(path, client)
        assert kind == "opinion"
        client.messages.create.assert_not_called()

    def test_no_client_leaves_unstamped(self, tmp_path: Path) -> None:
        path = _write(tmp_path, "Some claim.")
        assert stamp_claim_kind(path, None) == ""
        meta, _ = parse_frontmatter(path.read_text())
        assert "claim_kind" not in meta

    def test_failed_classification_writes_nothing(self, tmp_path: Path) -> None:
        path = _write(tmp_path, "Some claim.")
        before = path.read_text()
        client = _client("no json")
        assert stamp_claim_kind(path, client) == ""
        assert path.read_text() == before


class TestStampClaimKindConflict:
    """A raw file edited while it is being classified is re-planned, never overwritten."""

    @staticmethod
    def _editing_client(path: Path, edits: int) -> tuple[MagicMock, list[int]]:
        client = _client('{"claim_kind": "opinion"}')
        answer = client.messages.create.return_value
        calls: list[int] = []

        def create(*args: object, **kwargs: object) -> object:
            calls.append(1)
            if len(calls) <= edits:
                path.write_text(path.read_text() + f"Edited concurrently {len(calls)}.\n")
            return answer

        client.messages.create.side_effect = create
        return client, calls

    def test_edit_during_classification_is_kept_and_stamped(self, tmp_path: Path) -> None:
        path = _write(tmp_path, "The onboarding flow feels clunky.")
        client, calls = self._editing_client(path, edits=1)
        assert stamp_claim_kind(path, client) == "opinion"
        text = path.read_text()
        assert "Edited concurrently 1." in text
        assert parse_frontmatter(text)[0].get("claim_kind") == "opinion"
        assert len(calls) == 2  # re-planned once against the edited file

    def test_a_kind_that_appeared_meanwhile_is_not_overwritten(self, tmp_path: Path) -> None:
        path = _write(tmp_path, "Tabs beat spaces.", frontmatter="name: probe\n")
        client = _client('{"claim_kind": "opinion"}')
        answer = client.messages.create.return_value

        def create(*args: object, **kwargs: object) -> object:
            path.write_text(path.read_text().replace("---\n", "---\nclaim_kind: fact\n", 1))
            return answer

        client.messages.create.side_effect = create
        assert stamp_claim_kind(path, client) == "fact"
        assert parse_frontmatter(path.read_text())[0].get("claim_kind") == "fact"

    def test_gives_up_after_bounded_attempts_and_writes_nothing_stale(self, tmp_path: Path) -> None:
        path = _write(tmp_path, "Some claim.")
        client, calls = self._editing_client(path, edits=99)
        assert stamp_claim_kind(path, client) == ""
        text = path.read_text()
        assert "claim_kind" not in text
        assert "Edited concurrently 3." in text
        assert len(calls) == 3


# ---------------------------------------------------------------------------
# tier0 round-trip + parse_claim_kind fail-open
# ---------------------------------------------------------------------------


class TestClaimKindRoundTrip:
    def test_tier0_passthrough_preserves_claim_kind(self, tmp_path: Path, content_reader) -> None:
        wiki_root = tmp_path / "wiki"
        wiki_root.mkdir()
        raw = tmp_path / "raw.md"
        raw.write_text(
            "---\n"
            "uid: '12345'\n"
            "type: reference\n"
            "name: Deploy target opinion\n"
            "claim_kind: opinion\n"
            "---\n"
            "Fly.io is the nicer platform.\n",
            encoding="utf-8",
        )
        from athenaeum.models import RawFile

        rf = RawFile(
            path=raw,
            source="sessions",
            timestamp="20240407T120000Z",
            uuid8="aabb0011",
            _content=raw.read_text(encoding="utf-8"),
            reader=content_reader,
        )
        index = load_entity_index(wiki_root, reader=content_reader)
        wiki_res = storage.resolve_store_arg(wiki_root, "wiki_root")
        entity = tier0_passthrough(
            rf,
            index,
            wiki_res.store,
            ["reference"],
            location=wiki_res.location,
        )
        assert entity is not None
        written = (wiki_root / entity.filename).read_text(encoding="utf-8")
        meta, _ = parse_frontmatter(written)
        assert meta.get("claim_kind") == "opinion"
        assert parse_claim_kind(meta) == "opinion"

    def test_parse_claim_kind_absent_is_unclassified(self) -> None:
        assert parse_claim_kind(None) == ""
        assert parse_claim_kind({}) == ""
        assert parse_claim_kind({"claim_kind": ""}) == ""

    def test_parse_claim_kind_invalid_fails_open(self) -> None:
        assert parse_claim_kind({"claim_kind": "vibe"}) == ""
        assert parse_claim_kind({"claim_kind": 42}) == ""

    def test_parse_claim_kind_valid(self) -> None:
        for kind in (
            "fact",
            "observation",
            "opinion",
            "decision",
            "policy",
            "definition",
        ):
            assert parse_claim_kind({"claim_kind": kind}) == kind
