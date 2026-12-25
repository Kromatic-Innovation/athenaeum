# SPDX-License-Identifier: Apache-2.0
"""The batch transport builds the excluded-record index once per run (athenaeum#4191)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch, pii
from athenaeum.batch import ExcludedIndexCache, process_batch_run
from athenaeum.models import TokenUsage
from athenaeum.pii_attribution import (
    build_attribution_context,
    scrub_compiled_contact_tokens,
)
from athenaeum.tiers import resolve_address_named_classifications
from tests.store_support import wiki_index
from tests.test_4188_batch_money_gaps import _slow_batches
from tests.test_4188_batch_orphan_spend import _quick_polls
from tests.test_address_entity_resolution_1126 import (
    EXCLUDED_CONFIG,
    VALID_ACCESS,
    VALID_TYPES,
    _classified,
    _classify_or_merge_responder,
    _fake_client,
    _raw,
    _store,
    _write_page,
    _write_record,
)
from tests.test_batch_deadline_4159 import _raws, _run, _run_setup
from tests.test_batch_mode import _open_stores  # noqa: F401  (autouse)

_NAMES = ["alex", "blair", "casey", "drew", "erin"]
_ADDRESSES = [f"{n}@example.org" for n in _NAMES]


def _seed(tmp_path: Path, names: list[str]) -> Path:
    knowledge = tmp_path / "knowledge"
    (knowledge / "wiki").mkdir(parents=True)
    for n in names:
        _write_page(knowledge / "wiki", n, name=f"{n.title()} Widget")
        _write_record(
            pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG),
            f"{n}-contact.md",
            uid=n,
            fields=f"emails:\n  - {n}@example.org\n",
        )
    return knowledge


@pytest.fixture
def scans(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    """One entry per surface scan an excluded-record index makes."""
    seen: list[Path] = []
    real = pii.ExcludedRecordIndex._ensure_loaded

    def counting(self: pii.ExcludedRecordIndex) -> None:
        if not self._loaded:
            seen.append(self.contacts_root)
        real(self)

    monkeypatch.setattr(pii.ExcludedRecordIndex, "_ensure_loaded", counting)
    return seen


def _batch(
    knowledge: Path,
    names: str | list[str],
    content_reader: Any,
    *,
    indexes: ExcludedIndexCache | None = None,
    filename: str = "note.md",
) -> Any:
    raw = _raw(
        knowledge / "raw" / "producer",
        "A note about the widget calibration meeting.\n",
        filename,
        content_reader=content_reader,
    )
    client = _fake_client(_classify_or_merge_responder(names))
    return process_batch_run(
        [raw],
        wiki_index(knowledge / "wiki", reader=content_reader),
        _store(knowledge),
        client,
        VALID_TYPES,
        [],
        VALID_ACCESS,
        usage=TokenUsage(),
        config=EXCLUDED_CONFIG,
        max_api_calls=100,
        sleep=lambda _s: None,
        write_client=client,
        excluded_indexes=indexes,
    )


def test_five_addresses_build_the_index_once(
    tmp_path: Path, content_reader, scans: list[Path]
) -> None:
    result = _batch(_seed(tmp_path, _NAMES), _ADDRESSES, content_reader)

    assert result.updated == 5 and result.escalated == 0
    assert len(scans) == 1


def test_no_address_named_classification_builds_nothing(
    tmp_path: Path, content_reader, scans: list[Path]
) -> None:
    _batch(_seed(tmp_path, ["alex"]), "Alex Widget", content_reader)

    assert scans == []


def test_two_batches_of_one_run_share_one_build(
    tmp_path: Path, content_reader, scans: list[Path]
) -> None:
    knowledge = _seed(tmp_path, ["alex", "blair"])
    indexes = ExcludedIndexCache()

    for n in ("alex", "blair"):
        out = _batch(
            knowledge,
            f"{n}@example.org",
            content_reader,
            indexes=indexes,
            filename=f"{n}.md",
        )
        assert out.updated == 1

    assert len(scans) == 1


def test_a_record_written_earlier_in_the_run_is_found(
    tmp_path: Path, content_reader, scans: list[Path]
) -> None:
    knowledge = _seed(tmp_path, ["alex"])
    _write_page(knowledge / "wiki", "blair", name="Blair Widget")
    indexes = ExcludedIndexCache()
    _batch(knowledge, "alex@example.org", content_reader, indexes=indexes)

    store = _store(knowledge)
    pii.record_observed_contact_value(
        pii.contacts_surface_root(store, EXCLUDED_CONFIG),
        "blair@example.org",
        uid="blair",
        source="raw/producer/earlier.md",
        observed_at="2026-01-01",
        index=indexes.get(store, EXCLUDED_CONFIG),
    )
    out = _batch(
        knowledge,
        "blair@example.org",
        content_reader,
        indexes=indexes,
        filename="later.md",
    )

    assert (out.updated, out.escalated) == (1, 0)
    assert len(scans) == 1


def test_the_shared_index_resolves_what_a_per_address_build_does(tmp_path: Path) -> None:
    knowledge = _seed(tmp_path, ["alex", "blair"])
    root = pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG)
    _write_record(
        root, "twin.md", uid="blair", fields="emails:\n  - shared@example.org\n"
    )
    _write_record(
        root, "other.md", uid="alex", fields="emails:\n  - shared@example.org\n"
    )
    addresses = [
        "alex@example.org",
        "nobody@example.org",
        "shared@example.org",
        "blair@example.org",
    ]

    def outcome(**kwargs: Any) -> Any:
        return resolve_address_named_classifications(
            [_classified(a) for a in addresses],
            store=_store(knowledge),
            config=EXCLUDED_CONFIG,
            **kwargs,
        )

    shared = outcome(
        excluded_index=ExcludedIndexCache().get(_store(knowledge), EXCLUDED_CONFIG)
    )
    each = outcome()

    assert (shared.resolved, shared.declined) == (each.resolved, each.declined)
    assert shared.resolved and shared.declined


def test_the_run_passes_one_cache_to_the_collect_and_the_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _clock, client = _run_setup(tmp_path, monkeypatch)
    _quick_polls(monkeypatch, timeout=60.0)
    _create, real_retrieve = _slow_batches(client, monkeypatch, "t2-")
    with monkeypatch.context() as slow:
        slow.setattr(
            client.batches,
            "retrieve",
            lambda batch_id: type(real_retrieve(batch_id))(
                id=batch_id, processing_status="in_progress"
            ),
        )
        _run(root)
    monkeypatch.setattr(client.batches, "create", _create)
    (_raws(root)[0].parent / "20240101T000000Z-ffffffff.md").write_text(
        "Standalone fact about WidgetZ gadget.\n", encoding="utf-8"
    )

    passed: list[Any] = []
    real = batch.process_batch_run

    def spy(*args: Any, **kwargs: Any) -> Any:
        passed.append(kwargs.get("excluded_indexes"))
        return real(*args, **kwargs)

    monkeypatch.setattr(batch, "process_batch_run", spy)
    _run(root)

    assert len(passed) == 2
    assert passed[0] is not None and passed[0] is passed[1]


def test_an_address_the_scrub_filed_is_found_later_in_the_run(
    tmp_path: Path, content_reader, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ATHENAEUM_ATTRIBUTION_MODE", "enforce")
    knowledge = _seed(tmp_path, ["alex"])
    _write_page(knowledge / "wiki", "blair", name="Blair Widget")
    indexes = ExcludedIndexCache()
    _batch(knowledge, "alex@example.org", content_reader, indexes=indexes)
    store = _store(knowledge)
    context = build_attribution_context(
        store,
        EXCLUDED_CONFIG,
        excluded_index=indexes.get(store, EXCLUDED_CONFIG),
    )

    scrub_compiled_contact_tokens(
        "Reach Blair Widget at blair@example.org.",
        subject_uid="blair",
        source_ref="raw/producer/earlier.md",
        context=context,
        target_name="Blair Widget",
    )

    assert context.excluded_index.by_identifier("blair@example.org") is not None
