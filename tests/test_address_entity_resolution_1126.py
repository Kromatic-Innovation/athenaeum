# SPDX-License-Identifier: Apache-2.0
"""Tier-2 classification must not mint a NEW entity named after a bare email
address (issue athenaeum#1126).

Before this fix, an intake statement whose subject was a bare email address
was classified as a NEW person entity NAMED AFTER that address, minting an
orphan wiki page nothing reads by address and putting a raw address into a
wiki page's ``name:``/title/filename (the standing ``wiki-contacts-no-email``
violation). :func:`athenaeum.tiers.resolve_address_named_classifications`
closes this by resolving an address-shaped classification through the
sanctioned reverse lookup (:func:`athenaeum.identity_resolution.resolve_handle_query`)
or DECLINING it (paired with a Tier-4 escalation so the fact survives) —
never minting the address-named page.

One test class per group:

- ``TestDirectPath`` — AC1/AC2, the AC5 regression guard: an address carried
  on a real excluded contact record resolves to that person, never becomes
  its own page.
- ``TestDecline`` — AC3, both decline reasons (unresolvable address,
  ambiguous multi-address subject).
- ``TestFastPathIsANoOp`` — the fast path performs NO lookup for an ordinary
  (non-address) classification.
- ``TestAC4NoAddressNamedNewEntity`` — no ``kept`` member with ``is_new`` true
  ever carries an email-shaped name.
- ``TestSyncTransportWiring`` — through ``librarian.process_one``: resolved
  addresses become ``update`` actions, declined addresses escalate (even as
  the file's only classification, the empty-``actions`` early-return case).
- ``TestBatchTransportParity`` — the same two outcomes through
  ``batch.process_batch_run``, including the ``st.done`` early-unlink branch.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import MagicMock

import pytest

from athenaeum import identity_resolution, pii
from athenaeum.batch import process_batch_run
from athenaeum.config import DEFAULT_CLASSIFY_MODEL
from athenaeum.librarian import process_one
from athenaeum.models import (
    ClassifiedEntity,
    EntityIndex,
    RawFile,
    RawFileOverBudgetError,
    TokenUsage,
    WikiEntity,
)
from athenaeum.storage import facade_for, loading, resolve_store_arg
from athenaeum.tiers import resolve_address_named_classifications, tier4_escalate
from tests.conftest import FakeLLMClient
from tests.store_support import wiki_index


def _wiki_store(wiki: Path) -> Any:
    """The store whose wiki is the folder *wiki* (a detached one over it)."""

    return resolve_store_arg(wiki, "wiki_root").store

EXCLUDED_CONFIG: dict[str, object] = {"storage": {"mapping": {"pii": "excluded"}}}

VALID_TYPES = ["person", "company", "concept", "reference"]
VALID_ACCESS = ["open", "internal", "confidential", "personal"]


# ---------------------------------------------------------------------------
# Fixture helpers — copied shape from tests/test_recall_identity_resolution.py
# (this issue's precedent for building a knowledge root + wiki + excluded
# contacts surface); no new fixture scaffold invented.
# ---------------------------------------------------------------------------


def _store(knowledge: Path) -> Any:
    """The store over the knowledge root *knowledge* (athenaeum#3919)."""
    return facade_for(knowledge, EXCLUDED_CONFIG)


def _write_page(
    wiki_root: Path,
    uid: str,
    *,
    name: str,
    entity_type: str = "person",
    extra: str = "",
) -> Path:
    wiki_root.mkdir(parents=True, exist_ok=True)
    path = wiki_root / f"{uid}.md"
    path.write_text(
        f"---\nuid: {uid}\nname: {name}\ntype: {entity_type}\n{extra}---\n\n"
        f"{name} works on widget calibration.\n",
        encoding="utf-8",
    )
    return path


def _write_record(
    root: Path,
    filename: str,
    *,
    uid: str | None,
    fields: str,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    path = root / filename
    uid_line = f"uid: {uid}\n" if uid is not None else ""
    path.write_text(
        f"---\n{uid_line}pii: true\n{fields}---\n\nArchival data.\n",
        encoding="utf-8",
    )
    return path


def _classified(name: str, *, observations: str = "") -> ClassifiedEntity:
    return ClassifiedEntity(
        name=name,
        entity_type="person",
        tags=[],
        access="internal",
        is_new=True,
        observations=observations,
    )


def _raw(raw_dir: Path, content: str, filename: str = "note.md", *, content_reader) -> RawFile:
    raw_dir.mkdir(parents=True, exist_ok=True)
    path = raw_dir / filename
    path.write_text(content, encoding="utf-8")
    return RawFile(path=path, source=raw_dir.name, timestamp="", uuid8="", reader=content_reader)


# ---------------------------------------------------------------------------
# AC1/AC2 — the direct path (AC5 regression guard)
# ---------------------------------------------------------------------------


class TestDirectPath:
    def test_resolves_to_the_owning_person_never_a_new_page(self, tmp_path: Path) -> None:
        knowledge = tmp_path / "knowledge"
        _write_page(knowledge / "wiki", "alex", name="Alex Widget")
        _write_record(
            pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG),
            "alex-contact.md",
            uid="alex",
            fields="emails:\n  - alex@example.org\n",
        )

        classified = [_classified("alex@example.org")]
        outcome = resolve_address_named_classifications(
            classified,
            store=_store(knowledge),
            config=EXCLUDED_CONFIG,
        )

        assert len(outcome.kept) == 1
        resolved_entity = outcome.kept[0]
        assert resolved_entity.is_new is False
        assert resolved_entity.existing_uid == "alex"
        assert resolved_entity.name == "Alex Widget"
        assert outcome.declined == ()
        assert outcome.resolved == (("alex@example.org", "alex", "Alex Widget"),)
        # No address-named entity anywhere in the outcome.
        assert not identity_resolution.carries_email_shape(resolved_entity.name)


# ---------------------------------------------------------------------------
# AC3 — decline
# ---------------------------------------------------------------------------


class TestDecline:
    def test_unresolvable_address_declines_no_match(self, tmp_path: Path) -> None:
        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)

        classified = [_classified("ghost@example.com")]
        outcome = resolve_address_named_classifications(
            classified,
            store=_store(knowledge),
            config=EXCLUDED_CONFIG,
        )

        assert outcome.kept == []
        assert outcome.declined == (("ghost@example.com", "no-match"),)
        assert outcome.resolved == ()

    def test_ambiguous_multi_address_subject_declines(self, tmp_path: Path) -> None:
        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)

        name = "Contact a@example.com or b@example.com"
        classified = [_classified(name)]
        outcome = resolve_address_named_classifications(
            classified,
            store=_store(knowledge),
            config=EXCLUDED_CONFIG,
        )

        assert outcome.kept == []
        assert outcome.declined == ((name, "ambiguous-subject"),)

    def test_not_handle_shaped_declines(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Pin the defensive not-handle-shaped branch (athenaeum#1126 QA nit).

        Given the caller already ran ``sole_email_token`` before reaching
        this branch, ``resolve_handle_query`` returning ``None`` for a
        value that just passed the email-shape check should not happen in
        production today — but the branch exists and must not silently
        read as dead code in a future coverage report.
        """
        knowledge = tmp_path / "knowledge"
        (knowledge / "wiki").mkdir(parents=True)

        monkeypatch.setattr(identity_resolution, "resolve_handle_query", lambda *a, **k: None)

        classified = [_classified("alex@example.org")]
        outcome = resolve_address_named_classifications(
            classified,
            store=_store(knowledge),
            config=EXCLUDED_CONFIG,
        )

        assert outcome.kept == []
        assert outcome.declined == (("alex@example.org", "not-handle-shaped"),)
        assert outcome.resolved == ()


# ---------------------------------------------------------------------------
# All four RESOLUTION_REASONS thread through this seam unchanged
# ---------------------------------------------------------------------------


def _corpus_for_record_without_uid(knowledge: Path, address: str) -> None:
    (knowledge / "wiki").mkdir(parents=True)
    _write_record(
        pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG),
        "no-uid-contact.md",
        uid=None,
        fields=f"emails:\n  - {address}\n",
    )


def _corpus_for_ambiguous(knowledge: Path, address: str) -> None:
    _write_page(knowledge / "wiki", "casey", name="Casey One")
    _write_page(knowledge / "wiki", "jordan", name="Jordan Two")
    contacts_root = pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG)
    _write_record(
        contacts_root, "casey-contact.md", uid="casey", fields=f"emails:\n  - {address}\n"
    )
    _write_record(
        contacts_root, "jordan-contact.md", uid="jordan", fields=f"emails:\n  - {address}\n"
    )


def _corpus_for_orphan_uid(knowledge: Path, address: str) -> None:
    (knowledge / "wiki").mkdir(parents=True)
    _write_record(
        pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG),
        "orphan-contact.md",
        uid="nowhere",
        fields=f"emails:\n  - {address}\n",
    )


def _corpus_for_no_match(knowledge: Path, address: str) -> None:
    (knowledge / "wiki").mkdir(parents=True)


class TestAllResolutionReasonsThreadThrough:
    """athenaeum#1126 QA nit: the single ``no-match`` case in ``TestDecline``
    gave 100% *line* coverage of ``resolution.reason or "no-match"`` without
    ever driving the other three closed-vocabulary reasons through this
    seam. Each is a real production shape on the excluded-contacts surface,
    not a hypothetical — swept together so the four-member
    ``RESOLUTION_REASONS`` vocabulary is visibly exhaustive at one call
    site."""

    @pytest.mark.parametrize(
        ("reason", "build_corpus"),
        [
            ("no-match", _corpus_for_no_match),
            ("record-without-uid", _corpus_for_record_without_uid),
            ("ambiguous", _corpus_for_ambiguous),
            ("orphan-uid", _corpus_for_orphan_uid),
        ],
        ids=["no-match", "record-without-uid", "ambiguous", "orphan-uid"],
    )
    def test_reason_threads_through_unchanged(
        self,
        tmp_path: Path,
        reason: str,
        build_corpus: Callable[[Path, str], None],
    ) -> None:
        knowledge = tmp_path / "knowledge"
        address = "subject@example.org"
        build_corpus(knowledge, address)

        classified = [_classified(address)]
        outcome = resolve_address_named_classifications(
            classified,
            store=_store(knowledge),
            config=EXCLUDED_CONFIG,
        )

        assert outcome.kept == []
        assert outcome.declined == ((address, reason),)


# ---------------------------------------------------------------------------
# No-op fast path — no lookup of any kind for a non-address classification
# ---------------------------------------------------------------------------


class TestFastPathIsANoOp:
    def test_ordinary_classification_unchanged_and_no_lookup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _must_not_be_called(*_args: Any, **_kwargs: Any) -> Any:
            raise AssertionError(
                "resolve_handle_query must not be called on the fast path (athenaeum#1126)"
            )

        monkeypatch.setattr(identity_resolution, "resolve_handle_query", _must_not_be_called)

        knowledge = tmp_path / "knowledge"
        classified = [_classified("Ada Lovelace")]
        outcome = resolve_address_named_classifications(
            classified,
            store=_store(knowledge),
            config=EXCLUDED_CONFIG,
        )

        assert outcome.kept == classified
        assert outcome.kept[0].name == "Ada Lovelace"
        assert outcome.kept[0].is_new is True
        assert outcome.declined == ()
        assert outcome.resolved == ()


# ---------------------------------------------------------------------------
# AC4 — no address ever survives as a NEW entity's name
# ---------------------------------------------------------------------------


class TestAC4NoAddressNamedNewEntity:
    def test_mixed_corpus_never_keeps_a_new_address_named_entity(self, tmp_path: Path) -> None:
        knowledge = tmp_path / "knowledge"
        _write_page(knowledge / "wiki", "alex", name="Alex Widget")
        _write_record(
            pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG),
            "alex-contact.md",
            uid="alex",
            fields="emails:\n  - alex@example.org\n",
        )

        classified = [
            _classified("alex@example.org"),  # resolves
            _classified("ghost@example.com"),  # declines: no-match
            _classified("a@example.com or b@example.com"),  # declines: ambiguous
            _classified("Ada Lovelace"),  # ordinary, unaffected
        ]
        outcome = resolve_address_named_classifications(
            classified,
            store=_store(knowledge),
            config=EXCLUDED_CONFIG,
        )

        for c in outcome.kept:
            if c.is_new:
                assert not identity_resolution.carries_email_shape(c.name), c.name
        # Only the resolved address and the ordinary name survive.
        assert {c.name for c in outcome.kept} == {"Alex Widget", "Ada Lovelace"}


# ---------------------------------------------------------------------------
# Sync-transport wiring — librarian.process_one
# ---------------------------------------------------------------------------


class TestSyncTransportWiring:
    def test_resolved_address_produces_update_not_create(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        _write_page(wiki, "alex", name="Alex Widget")
        _write_record(
            pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG),
            "alex-contact.md",
            uid="alex",
            fields="emails:\n  - alex@example.org\n",
        )
        raw = _raw(
            knowledge / "raw" / "producer",
            "Saw alex@example.org at the widget calibration meeting.\n",
            content_reader=content_reader,
        )

        def _fake_tier2_classify(*_args: Any, **_kwargs: Any) -> list[ClassifiedEntity]:
            return [
                _classified(
                    "alex@example.org",
                    observations="Saw alex@example.org at the widget calibration meeting.",
                )
            ]

        monkeypatch.setattr("athenaeum.librarian.tier2_classify", _fake_tier2_classify)

        write_client = FakeLLMClient(
            text=json.dumps(
                {"ops": [{"op": "append_section", "text": "Seen at calibration meeting."}]}
            )
        )
        classify_client = MagicMock()
        classify_client.messages.create.side_effect = AssertionError(
            "tier2_classify is monkeypatched — the real classify client must never be called"
        )

        result = process_one(
            raw,
            wiki_index(wiki, reader=content_reader),
            _store(knowledge),
            classify_client,
            valid_types=VALID_TYPES,
            valid_tags=[],
            valid_access=VALID_ACCESS,
            config=EXCLUDED_CONFIG,
            write_client=write_client,
        )

        assert result.created == []
        assert result.updated == ["alex"]
        assert result.escalated == []

        page_text = (wiki / "alex.md").read_text(encoding="utf-8")
        assert "Seen at calibration meeting." in page_text
        # No address-named page was ever created.
        assert not any(identity_resolution.carries_email_shape(p.stem) for p in wiki.glob("*.md"))
        assert sorted(p.name for p in wiki.glob("*.md")) == ["alex.md"]

    def test_declined_address_escalates_even_as_the_only_classification(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        raw = _raw(
            knowledge / "raw" / "producer",
            "A note about ghost@example.com with no other subject.\n",
            content_reader=content_reader,
        )

        def _fake_tier2_classify(*_args: Any, **_kwargs: Any) -> list[ClassifiedEntity]:
            return [
                _classified(
                    "ghost@example.com",
                    observations="A note about ghost@example.com with no other subject.",
                )
            ]

        monkeypatch.setattr("athenaeum.librarian.tier2_classify", _fake_tier2_classify)

        classify_client = MagicMock()
        classify_client.messages.create.side_effect = AssertionError(
            "tier2_classify is monkeypatched — the real classify client must never be called"
        )
        write_client = MagicMock()
        write_client.messages.create.side_effect = AssertionError(
            "No actions survive the address-resolution gate here — tier-3 "
            "must never be called (athenaeum#1126 empty-actions early return)"
        )

        result = process_one(
            raw,
            wiki_index(wiki, reader=content_reader),
            _store(knowledge),
            classify_client,
            valid_types=VALID_TYPES,
            valid_tags=[],
            valid_access=VALID_ACCESS,
            config=EXCLUDED_CONFIG,
            write_client=write_client,
        )

        assert result.created == []
        assert result.updated == []
        assert len(result.escalated) == 1

        pending = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        assert "ghost@example.com" in pending
        assert "no other subject" in pending  # the raw statement text survives
        # No wiki page whose filename or `name:` carries an address.
        pages = list(wiki.glob("*.md"))
        assert all(p.name == "_pending_questions.md" for p in pages)


class TestOverBudgetInterleave:
    """athenaeum#1126 QA blocking finding: process_one's RawFileOverBudgetError
    except-block (librarian.py) flushes ``address_escalations + exc.escalations``
    through ``_apply_tier3_results`` BEFORE re-raising — the one path where
    writes and re-raise interleave, and precisely the fact-preservation
    invariant this issue turns on. Drives it with a file whose
    classifications include one DECLINED address (ghost@example.com) plus
    one surviving ordinary action (Widget Alpha, which tier3_derive_actions
    never gets to finish because the budget trips first)."""

    def test_declined_address_escalation_survives_the_budget_trip(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        raw = _raw(
            knowledge / "raw" / "producer",
            "Widget Alpha shipped. Also a note about ghost@example.com with no other subject.\n",
            content_reader=content_reader,
        )

        def _fake_tier2_classify(*_args: Any, **_kwargs: Any) -> list[ClassifiedEntity]:
            return [
                _classified("Widget Alpha", observations="Widget Alpha shipped."),
                _classified(
                    "ghost@example.com",
                    observations=("Also a note about ghost@example.com with no other subject."),
                ),
            ]

        monkeypatch.setattr("athenaeum.librarian.tier2_classify", _fake_tier2_classify)

        def _fake_tier3_derive_actions(*_args: Any, **_kwargs: Any) -> Any:
            # Simulates the budget tripping before Widget Alpha's create
            # action completes: no partial progress of its own, so this
            # test isolates address_escalations as the ONLY thing that
            # must survive the interleave.
            raise RawFileOverBudgetError(
                raw.ref, bound="llm_calls", detail="1 call(s) > 1-call limit"
            )

        monkeypatch.setattr("athenaeum.librarian.tier3_derive_actions", _fake_tier3_derive_actions)

        classify_client = MagicMock()
        classify_client.messages.create.side_effect = AssertionError(
            "tier2_classify is monkeypatched — the real classify client must never be called"
        )
        write_client = MagicMock()
        write_client.messages.create.side_effect = AssertionError(
            "tier3_derive_actions is monkeypatched to raise before any real call"
        )

        with pytest.raises(RawFileOverBudgetError):
            process_one(
                raw,
                wiki_index(wiki, reader=content_reader),
                _store(knowledge),
                classify_client,
                valid_types=VALID_TYPES,
                valid_tags=[],
                valid_access=VALID_ACCESS,
                config=EXCLUDED_CONFIG,
                write_client=write_client,
            )

        # The declined address's escalation landed even though the file
        # was never fully processed (the exception still propagated above).
        pending = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        assert "ghost@example.com" in pending
        assert "no other subject" in pending
        # Nothing else was written — the over-budget file's create action
        # never completed, and no address-named page exists either.
        assert list(wiki.glob("*.md")) == [wiki / "_pending_questions.md"]


# ---------------------------------------------------------------------------
# Batch-transport parity — batch.process_batch_run
# ---------------------------------------------------------------------------


class _FakeBatches:
    """Minimal ``client.messages.batches`` double — every batch ends
    immediately (no polling), results keyed off the request content via
    *responder*. Trimmed from ``tests/test_batch_mode.py``'s fuller double
    (no failure/truncation variants — not needed here)."""

    def __init__(self, responder: Callable[[dict[str, Any]], str]) -> None:
        self._responder = responder
        self.submitted: list[list[dict[str, Any]]] = []

    def create(self, *, requests: list[dict[str, Any]]) -> SimpleNamespace:
        requests = list(requests)
        self.submitted.append(requests)
        return SimpleNamespace(id=f"batch_{len(self.submitted)}", processing_status="ended")

    def retrieve(self, batch_id: str) -> SimpleNamespace:
        return SimpleNamespace(id=batch_id, processing_status="ended")

    def results(self, batch_id: str) -> Any:
        idx = int(batch_id.split("_")[1]) - 1
        for req in self.submitted[idx]:
            user_msg = req["params"]["messages"][0]["content"]
            yield SimpleNamespace(
                custom_id=req["custom_id"],
                result=SimpleNamespace(
                    type="succeeded",
                    message=SimpleNamespace(
                        content=[SimpleNamespace(text=self._responder(req["params"]))],
                        stop_reason=None,
                        usage=SimpleNamespace(
                            input_tokens=10,
                            output_tokens=10,
                            cache_creation_input_tokens=0,
                            cache_read_input_tokens=0,
                        ),
                    ),
                ),
            )
            _ = user_msg


def _fake_client(responder: Callable[[dict[str, Any]], str]) -> SimpleNamespace:
    batches = _FakeBatches(responder)

    def _unexpected_sync_create(**_kwargs: Any) -> Any:
        raise AssertionError("unexpected synchronous messages.create in batch mode")

    return SimpleNamespace(
        messages=SimpleNamespace(create=_unexpected_sync_create, batches=batches)
    )


def _classify_or_merge_responder(
    address_name: str | list[str],
) -> Callable[[dict[str, Any]], str]:
    """Build a batch responder for both the tier-2 classify call and any
    tier-3 merge call. *address_name* is a single subject name (the common
    case) or a list of names, all returned as separate tier-2
    classifications from ONE classify call (the mixed resolve+decline
    case)."""
    names = [address_name] if isinstance(address_name, str) else address_name

    def _responder(params: dict[str, Any]) -> str:
        user_msg = params["messages"][0]["content"]
        if params.get("model") == DEFAULT_CLASSIFY_MODEL:
            return json.dumps(
                [
                    {
                        "name": name,
                        "entity_type": "person",
                        "tags": [],
                        "access": "internal",
                        "observations": user_msg[:200],
                    }
                    for name in names
                ]
            )
        if "## Existing page content" in user_msg:
            return json.dumps(
                {"ops": [{"op": "append_section", "text": "Seen at calibration meeting."}]}
            )
        raise AssertionError(f"unrecognized batch request: {user_msg[:120]}")

    return _responder


class TestBatchTransportParity:
    def test_resolved_address_produces_update_not_create(
        self, tmp_path: Path, content_reader
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        _write_page(wiki, "alex", name="Alex Widget")
        _write_record(
            pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG),
            "alex-contact.md",
            uid="alex",
            fields="emails:\n  - alex@example.org\n",
        )
        raw = _raw(
            knowledge / "raw" / "producer",
            "Saw alex@example.org at the widget calibration meeting.\n",
            content_reader=content_reader,
        )

        client = _fake_client(_classify_or_merge_responder("alex@example.org"))
        result = process_batch_run(
            [raw],
            wiki_index(wiki, reader=content_reader),
            _store(knowledge),
            client,
            VALID_TYPES,
            [],
            VALID_ACCESS,
            usage=TokenUsage(),
            config=EXCLUDED_CONFIG,
            max_api_calls=100,
            provider="api",
            sleep=lambda _s: None,
            write_client=client,
        )

        assert result.created == 0
        assert result.updated == 1
        assert result.escalated == 0
        assert not result.failed_refs

        page_text = (wiki / "alex.md").read_text(encoding="utf-8")
        assert "Seen at calibration meeting." in page_text
        assert sorted(p.name for p in wiki.glob("*.md")) == ["alex.md"]
        assert not raw.path.exists()

    def test_declined_address_escalates_on_st_done_early_branch(
        self, tmp_path: Path, content_reader
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        raw = _raw(
            knowledge / "raw" / "producer",
            "A note about ghost@example.com with no other subject.\n",
            content_reader=content_reader,
        )

        client = _fake_client(_classify_or_merge_responder("ghost@example.com"))
        result = process_batch_run(
            [raw],
            wiki_index(wiki, reader=content_reader),
            _store(knowledge),
            client,
            VALID_TYPES,
            [],
            VALID_ACCESS,
            usage=TokenUsage(),
            config=EXCLUDED_CONFIG,
            max_api_calls=100,
            provider="api",
            sleep=lambda _s: None,
            write_client=client,
        )

        assert result.created == 0
        assert result.updated == 0
        assert result.escalated == 1
        assert not result.failed_refs
        # No tier-3 batch was ever submitted — the file had zero surviving
        # actions after the decline (st.done early branch).
        assert len(client.messages.batches.submitted) == 1

        pending = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        assert "ghost@example.com" in pending
        assert "no other subject" in pending
        pages = list(wiki.glob("*.md"))
        assert all(p.name == "_pending_questions.md" for p in pages)
        assert not raw.path.exists()

    def test_mixed_resolve_and_decline_in_the_same_finalize_pass(
        self, tmp_path: Path, content_reader
    ) -> None:
        """athenaeum#1126 QA blocking finding: neither prior batch test
        proves batch.py:854's ``escalations = list(st.address_escalations)``
        reaches ``tier4_escalate`` on the non-``st.done`` finalize path — one
        covered an all-resolved file, the other an all-declined (``st.done``)
        file. The production-realistic shape is ONE raw note naming both a
        resolvable subject and an unresolvable one: the write (alex's page
        update) and the escalation (ghost's decline) must both land in the
        SAME finalize iteration."""
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        _write_page(wiki, "alex", name="Alex Widget")
        _write_record(
            pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG),
            "alex-contact.md",
            uid="alex",
            fields="emails:\n  - alex@example.org\n",
        )
        raw = _raw(
            knowledge / "raw" / "producer",
            "Saw alex@example.org at the widget calibration meeting. Also a "
            "note about ghost@example.com with no other subject.\n",
            content_reader=content_reader,
        )

        client = _fake_client(
            _classify_or_merge_responder(["alex@example.org", "ghost@example.com"])
        )
        result = process_batch_run(
            [raw],
            wiki_index(wiki, reader=content_reader),
            _store(knowledge),
            client,
            VALID_TYPES,
            [],
            VALID_ACCESS,
            usage=TokenUsage(),
            config=EXCLUDED_CONFIG,
            max_api_calls=100,
            provider="api",
            sleep=lambda _s: None,
            write_client=client,
        )

        assert result.created == 0
        assert result.updated == 1
        assert result.escalated == 1
        assert not result.failed_refs
        # Two batches: one tier-2 classify, one tier-3 merge (the resolved
        # address's update action) — this file had a surviving action, so
        # it went through the main try branch, not the st.done early one.
        assert len(client.messages.batches.submitted) == 2

        page_text = (wiki / "alex.md").read_text(encoding="utf-8")
        assert "Seen at calibration meeting." in page_text
        pending = (wiki / "_pending_questions.md").read_text(encoding="utf-8")
        assert "ghost@example.com" in pending
        assert "no other subject" in pending
        # Alex's page updated, the pending-questions escalation written —
        # no address-named page anywhere.
        assert sorted(p.name for p in wiki.glob("*.md")) == [
            "_pending_questions.md",
            "alex.md",
        ]
        assert not raw.path.exists()


class TestBatchEscalationStore3919:
    """athenaeum#3919: both batch escalation flushes hand ``tier4_escalate`` the run's
    store when the wiki is that store's default one, and no store for a bare wiki path."""

    @staticmethod
    def _record(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
        seen: list[dict[str, Any]] = []

        def recording(*args: Any, **kwargs: Any) -> int:
            seen.append(dict(kwargs))
            return tier4_escalate(*args, **kwargs)

        monkeypatch.setattr("athenaeum.batch.tier4_escalate", recording)
        return seen

    @staticmethod
    def _run(
        raw: RawFile,
        wiki: Path,
        store: Any,
        client: Any,
        content_reader,
        knowledge_store: Any = None,
    ) -> Any:
        return process_batch_run(
            [raw],
            wiki_index(wiki, reader=content_reader),
            store,
            client,
            VALID_TYPES,
            [],
            VALID_ACCESS,
            usage=TokenUsage(),
            config=EXCLUDED_CONFIG,
            max_api_calls=100,
            provider="api",
            sleep=lambda _s: None,
            write_client=client,
            knowledge_store=knowledge_store,
        )

    def test_the_st_done_flush_gets_the_store(
        self, tmp_path: Path, content_reader, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._record(monkeypatch)
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        raw = _raw(
            knowledge / "raw" / "producer",
            "A note about ghost@example.com with no other subject.\n",
            content_reader=content_reader,
        )
        store = _store(knowledge)
        client = _fake_client(_classify_or_merge_responder("ghost@example.com"))

        result = self._run(raw, wiki, store, client, content_reader)

        assert result.escalated == 1
        assert len(client.messages.batches.submitted) == 1  # the st.done branch
        assert [kw.get("store") for kw in seen] == [store]
        assert "ghost@example.com" in (wiki / "_pending_questions.md").read_text("utf-8")

    def test_the_main_finalize_flush_gets_the_store(
        self, tmp_path: Path, content_reader, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._record(monkeypatch)
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        _write_page(wiki, "alex", name="Alex Widget")
        store = _store(knowledge)
        _write_record(
            pii.contacts_surface_root(store, EXCLUDED_CONFIG),
            "alex-contact.md",
            uid="alex",
            fields="emails:\n  - alex@example.org\n",
        )
        raw = _raw(
            knowledge / "raw" / "producer",
            "Saw alex@example.org at the widget calibration meeting. Also a "
            "note about ghost@example.com with no other subject.\n",
            content_reader=content_reader,
        )
        client = _fake_client(
            _classify_or_merge_responder(["alex@example.org", "ghost@example.com"])
        )

        result = self._run(raw, wiki, store, client, content_reader)

        assert (result.updated, result.escalated) == (1, 1)
        assert len(client.messages.batches.submitted) == 2  # the main finalize branch
        assert [kw.get("store") for kw in seen] == [store]
        assert "ghost@example.com" in (wiki / "_pending_questions.md").read_text("utf-8")

    def test_a_bare_wiki_path_passes_the_callers_parent_store(
        self, tmp_path: Path, content_reader, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        seen = self._record(monkeypatch)
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        raw = _raw(
            knowledge / "raw" / "producer",
            "A note about ghost@example.com with no other subject.\n",
            content_reader=content_reader,
        )
        client = _fake_client(_classify_or_merge_responder("ghost@example.com"))
        bare = _wiki_store(wiki)
        parent = _store(knowledge)
        gate_stores: list[Any] = []

        def recording_gate(*args: Any, **kwargs: Any) -> Any:
            gate_stores.append((kwargs.get("store"), kwargs.get("location")))
            return resolve_address_named_classifications(*args, **kwargs)

        monkeypatch.setattr(
            "athenaeum.batch.resolve_address_named_classifications", recording_gate
        )

        result = self._run(raw, wiki, bare, client, content_reader, knowledge_store=parent)

        assert result.escalated == 1
        assert len(seen) == 1 and seen[0]["store"] is parent
        assert "ghost@example.com" in (wiki / "_pending_questions.md").read_text("utf-8")
        # athenaeum#3919: the address gate reads the knowledge root through the store
        # the caller handed over for the wiki's parent, not a store made from the folder.
        assert gate_stores and all(g == (parent, None) for g in gate_stores)

    def test_a_bare_wiki_store_without_knowledge_store_is_refused(
        self, tmp_path: Path, content_reader, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """athenaeum#3919: with the wiki not the default one of a store rooted at its
        parent, there is no store to read the knowledge root through; the batch run
        raises ``TypeError`` before it submits or writes anything."""
        seen = self._record(monkeypatch)
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True)
        raw = _raw(
            knowledge / "raw" / "producer",
            "A note about ghost@example.com with no other subject.\n",
            content_reader=content_reader,
        )
        client = _fake_client(_classify_or_merge_responder("ghost@example.com"))

        with pytest.raises(TypeError, match=r"pass knowledge_store="):
            self._run(raw, wiki, _wiki_store(wiki), client, content_reader)

        assert client.messages.batches.submitted == []
        assert seen == []
        assert not (wiki / "_pending_questions.md").exists()
        assert raw.path.exists()


# ---------------------------------------------------------------------------
# athenaeum#2180 — entity_index threading must not change the gate's answer
# under the write shapes a real compile run performs mid-run, and must cost
# at most one full EntityIndex build per compile run regardless of how many
# email-named candidates it resolves. See
# docs/design/librarian-email-gate-index-coherence.md for the full
# coherence analysis this test suite backs.
# ---------------------------------------------------------------------------


class TestEntityIndexCoherence2180:
    """AC1/AC2 (athenaeum#2180).

    ``test_create_edit_and_demote_mid_run_give_identical_results`` is AC1's
    fixture: a page is CREATED (mirroring ``tier3_create``'s own
    ``index.register()`` call), an unrelated page is EDITED in place (same
    uid/path), and a third is DEMOTED out of ``wiki/`` entirely (the
    oversize-page-gate's ``log_demote`` shape — the closest real analogue to
    a page going away mid-run while its uid is still live on the run's own
    index) — all within what simulates one compile run, all before a later
    candidate's lookup. The gate's answer for each of the three uids is
    asserted identical whether ``entity_index`` is threaded (the fix) or
    left ``None`` (the pre-athenaeum#2180 full-scan-per-candidate path).

    ``test_n_candidates_cause_at_most_one_full_index_build`` is AC2: N
    email-named candidates resolved through the real ``process_one``
    transport, sharing one run-scoped index, must not trigger more than the
    one full ``EntityIndex`` build the run already pays for at compile
    start.
    """

    def test_create_edit_and_demote_mid_run_give_identical_results(
        self, tmp_path: Path, content_reader
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        contacts_root = pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG)

        carol_path = _write_page(wiki, "carol", name="Carol Calibration")
        dave_path = _write_page(wiki, "dave", name="Dave Demoted")
        _write_record(
            contacts_root,
            "carol-contact.md",
            uid="carol",
            fields="emails:\n  - carol@example.org\n",
        )
        _write_record(
            contacts_root,
            "dave-contact.md",
            uid="dave",
            fields="emails:\n  - dave@example.org\n",
        )

        # The run's own starting index: exactly what `librarian.process_one`
        # / `batch.process_batch_run` hold as `index` at compile start.
        run_index = wiki_index(wiki, reader=content_reader)
        excluded_index = pii.ExcludedRecordIndex(contacts_root)

        def _answer(address: str, *, entity_index: EntityIndex | None) -> tuple[str, str]:
            outcome = resolve_address_named_classifications(
                [_classified(address)],
                store=_store(knowledge),
                config=EXCLUDED_CONFIG,
                excluded_index=excluded_index,
                entity_index=entity_index,
            )
            if outcome.resolved:
                _addr, uid, _display = outcome.resolved[0]
                return ("resolved", uid)
            _ref, reason = outcome.declined[0]
            return ("declined", reason)

        # Before any mid-run writes: threaded vs. fresh-scan already agree.
        assert _answer("carol@example.org", entity_index=run_index) == _answer(
            "carol@example.org", entity_index=None
        )

        # Mid-run event 1 — CREATE: the exact pair of calls `tier3_create`
        # makes (write the page, then `index.register(entity)`), so a page
        # created by an earlier candidate is visible to a later one.
        erin = WikiEntity(uid="erin", type="person", name="Erin Newcomer")
        (wiki / erin.filename).write_text(erin.render(), encoding="utf-8")
        run_index.register(erin)
        _write_record(
            contacts_root, "erin-contact.md", uid="erin", fields="emails:\n  - erin@example.org\n"
        )
        # excluded_index is rebuilt at this boundary, same as a real run must
        # do per resolve_handle_query's own athenaeum#850 staleness note —
        # orthogonal to this issue's entity_index question.
        excluded_index = pii.ExcludedRecordIndex(contacts_root)

        # Mid-run event 2 — EDIT an existing page in place: same uid, same
        # path, new content. No index update is needed or made for this —
        # _finish re-reads frontmatter fresh from disk regardless of which
        # index located the path.
        carol_path.write_text(
            "---\nuid: carol\nname: Carol Calibration\ntype: person\n---\n\n"
            "Edited mid-run.\n",
            encoding="utf-8",
        )

        # Mid-run event 3 — DEMOTE: dave's page is removed from wiki/
        # entirely (the oversize-page-gate's log_demote shape). No
        # register()-equivalent call exists for this disposition, so
        # run_index's `_by_uid["dave"]` now points at a path that no longer
        # exists — the stale-pointer case the coherence analysis's "which
        # answer wins" section covers.
        dave_path.unlink()

        for address in ("erin@example.org", "dave@example.org", "carol@example.org"):
            with_index = _answer(address, entity_index=run_index)
            without_index = _answer(address, entity_index=None)
            assert with_index == without_index, address

        # Erin (created mid-run) resolves; Dave (demoted mid-run) declines —
        # pin the actual outcomes, not just that they agree with each other.
        assert _answer("erin@example.org", entity_index=run_index) == ("resolved", "erin")
        assert _answer("dave@example.org", entity_index=run_index)[0] == "declined"

    def test_n_candidates_cause_at_most_one_full_index_build(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content_reader
    ) -> None:
        knowledge = tmp_path / "knowledge"
        wiki = knowledge / "wiki"
        contacts_root = pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG)

        n = 5
        for i in range(n):
            _write_page(wiki, f"p{i}", name=f"Person {i}")
            _write_record(
                contacts_root,
                f"p{i}-contact.md",
                uid=f"p{i}",
                fields=f"emails:\n  - p{i}@example.org\n",
            )

        build_calls: list[int] = []
        original_read = loading._read_page_records

        def _counting_read(locator: Any, reader: Any) -> Any:
            build_calls.append(1)
            return original_read(locator, reader)

        monkeypatch.setattr(loading, "_read_page_records", _counting_read)

        # The one full index build a compile run pays for, at compile start.
        run_index = wiki_index(wiki, reader=content_reader)
        excluded_index = pii.ExcludedRecordIndex(contacts_root)
        assert len(build_calls) == 1

        write_client = FakeLLMClient(
            text=json.dumps(
                {"ops": [{"op": "append_section", "text": "Seen in a note."}]}
            )
        )

        for i in range(n):

            def _fake_tier2_classify(
                *_args: Any, _addr: str = f"p{i}@example.org", **_kwargs: Any
            ) -> list[ClassifiedEntity]:
                return [_classified(_addr)]

            monkeypatch.setattr("athenaeum.librarian.tier2_classify", _fake_tier2_classify)

            raw = _raw(
                knowledge / "raw" / "producer",
                f"Saw p{i}@example.org today.\n",
                filename=f"note{i}.md",
                content_reader=content_reader,
            )
            classify_client = MagicMock()
            classify_client.messages.create.side_effect = AssertionError(
                "tier2_classify is monkeypatched"
            )

            result = process_one(
                raw,
                run_index,
                _store(knowledge),
                classify_client,
                valid_types=VALID_TYPES,
                valid_tags=[],
                valid_access=VALID_ACCESS,
                config=EXCLUDED_CONFIG,
                excluded_index=excluded_index,
                write_client=write_client,
            )
            assert result.updated == [f"p{i}"]

        # N email-named candidates, sharing the run's own index: zero
        # additional full builds — AC2's "at most one full index build".
        assert len(build_calls) == 1

