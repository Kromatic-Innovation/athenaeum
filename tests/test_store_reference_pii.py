# SPDX-License-Identifier: Apache-2.0
"""The pii and pii-attribution families accept a store (athenaeum#3900, plan athenaeum#3275).

Every converted function is called with the ``store`` fixture (a files-backed facade
over ``tmp_path``) and must answer what it answers for the path that store stands for.
The path forms stay covered by the existing tests of each module.
"""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii, pii_attribution, registry
from athenaeum._cmd_pii_restore import _post_apply_index_step
from athenaeum.models import RawFile
from athenaeum.person_hints import build_person_hints
from athenaeum.pii_classification_decision import CLASS_NOT_PII_ALIAS
from athenaeum.pii_restore import MARKER, SAFE_EMAIL_EXACT_DEFAULT, find_markers, safe_email_exact
from athenaeum.pii_verdicts import (
    is_marked_not_pii,
    ledger_scan_exclusions,
    load_is_pii_values,
    load_not_pii_allowlist,
    lookup_not_pii_verdict,
    record_is_pii,
    record_not_pii,
)
from athenaeum.storage import load_entity_index
from athenaeum.storage.runlock import RunLock

VALUE = "user@example-ssh-host.test"
OWNER_UID = "own00001"


@pytest.fixture
def wiki(store: Any, tmp_path: Path) -> Path:
    path = tmp_path / "wiki"
    path.mkdir(parents=True, exist_ok=True)
    (path / "alice001-alice-zhang.md").write_text(
        "---\nuid: alice001\ntype: person\nname: Alice Zhang\n"
        "emails:\n  - alice@example.test\n---\n\n# Alice Zhang\n\nWrite to ceo@example.test.\n",
        encoding="utf-8",
    )
    return path


def test_registry_builders_take_a_store(store: Any, wiki: Path) -> None:
    assert registry.build_registry(store)["entity_count"] == 0
    assert registry.build_body_email_index(store)["addresses"]
    # the sidecar is built by the command, so a lookup with none built finds nothing
    assert registry.lookup_body_email(store, "nobody@example.test") == []


def test_pii_verdicts_take_a_store(store: Any, wiki: Path, tmp_path: Path) -> None:
    with RunLock(tmp_path) as lock:
        entry = record_not_pii(
            store,
            page_id="auto-example-ssh",
            value=VALUE,
            verdict_class=CLASS_NOT_PII_ALIAS,
            decided_by="human:test",
            lock=lock,
        )
    assert entry.verdict == CLASS_NOT_PII_ALIAS
    assert lookup_not_pii_verdict(store, page_id="auto-example-ssh", value=VALUE) is not None
    assert is_marked_not_pii(store, page_id="auto-example-ssh", value=VALUE)
    assert VALUE in load_not_pii_allowlist(store)
    assert ledger_scan_exclusions(store) != []
    assert not is_marked_not_pii(store, page_id="other", value=VALUE)


def test_is_pii_verdicts_refuse_without_off_corpus_through_a_store(store: Any) -> None:
    refused = record_is_pii(page_id="p", value=VALUE, decided_by="human:test", store=store)
    assert refused == {"ok": False, "error_code": "erasure_class_refused", "pair": None}
    assert load_is_pii_values(store, config=None) == frozenset()


def test_pii_restore_reads_take_a_store(store: Any, wiki: Path, tmp_path: Path) -> None:
    assert safe_email_exact(store) == SAFE_EMAIL_EXACT_DEFAULT
    (wiki / "marked.md").write_text(f"before {MARKER} after\n", encoding="utf-8")
    contacts = tmp_path / "contacts"
    contacts.mkdir()
    via_store = find_markers(store, contacts)
    assert via_store and via_store[0].page_relpath == "wiki/marked.md"


def test_pii_scans_and_roots_take_a_store(
    store: Any, wiki: Path, tmp_path: Path, open_test_store: Any
) -> None:
    # The store a command resolves a bare directory to, and the store of its root.
    wiki_at = open_test_store.for_directory(wiki)
    detached = open_test_store(tmp_path)
    assert pii.iter_corpus_files(store) == pii.iter_corpus_files(
        wiki_at.store, location=wiki_at.location
    )
    assert pii.scan_corpus_pii(store) == pii.scan_corpus_pii(
        wiki_at.store, location=wiki_at.location
    ) != []
    assert pii.scan_excluded_by_name(store, {"alice001-alice-zhang.md"}) == (
        pii.scan_excluded_by_name(
            wiki_at.store, {"alice001-alice-zhang.md"}, location=wiki_at.location
        )
    )
    assert pii.contacts_surface_root(store, None) == pii.contacts_surface_root(detached, None)
    assert pii.excluded_surface_root("pii", store, None) == pii.excluded_surface_root(
        "pii", detached, None
    )
    assert pii.vault_page_path(store, None, "alice001") == pii.vault_page_path(
        detached, None, "alice001"
    )


def test_pii_entity_reads_take_a_store(
    store: Any, wiki: Path, tmp_path: Path, open_test_store: Any
) -> None:
    reader = store.content_reader()
    by_store = pii.read_entity(
        store, None, "alice001", reader=reader, surface_class="pii", include_excluded=False
    )
    by_path = pii.read_entity(
        open_test_store(tmp_path),
        None, "alice001", reader=reader, surface_class="pii", include_excluded=False
    )
    assert by_store is not None and by_path is not None
    assert by_store.frontmatter == by_path.frontmatter
    assert (
        pii.entity_read_by_uid(store, None, "alice001", reader=reader, include_excluded=False)
        is not None
    )
    assert [
        uid
        for uid, _ in pii.read_entities(
            store, None, ["alice001"], reader=reader, surface_class="pii"
        )
    ] == ["alice001"]
    assert pii.record_placement(store, None, None, reader=reader).kind == "ordinary"


def test_person_hints_take_a_store(
    store: Any, wiki: Path, tmp_path: Path, open_test_store: Any
) -> None:
    reader = store.content_reader()
    raw_path = tmp_path / "raw" / "s" / "a.md"
    raw_path.parent.mkdir(parents=True)
    raw_path.write_text("Alice Zhang agreed.", encoding="utf-8")
    raw = RawFile(path=raw_path, source="s", timestamp="", uuid8="", reader=reader)
    from athenaeum.person_registry import PersonRegistry

    index = load_entity_index(wiki, reader=reader)
    people = PersonRegistry(wiki)
    config = {"owner": {"uid": OWNER_UID}}
    by_store = build_person_hints(raw, store, index, people, config)
    wiki_store = open_test_store.for_directory(wiki).store
    by_path = build_person_hints(raw, wiki_store, index, people, config)
    assert [c["uid"] for c in by_store.candidates] == ["alice001"]
    assert by_store.candidates == by_path.candidates


def test_attribution_context_and_threshold_take_a_store(
    store: Any, wiki: Path, tmp_path: Path, open_test_store: Any
) -> None:
    by_store = pii_attribution.build_attribution_context(store, None)
    by_path = pii_attribution.build_attribution_context(open_test_store(tmp_path), None)
    assert by_store.contacts_root == by_path.contacts_root
    assert by_store.store is store
    assert by_path.store is not None
    assert by_store.store.directory("wiki") == by_path.store.directory("wiki") == wiki
    assert by_store.location is None
    wiki_at = open_test_store.for_directory(wiki)
    assert pii_attribution.threshold_for_class("x", None, store=store) == (
        pii_attribution.threshold_for_class(
            "x", None, store=wiki_at.store, location=wiki_at.location
        )
    )


def test_post_apply_index_step_takes_a_store(
    store: Any, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _post_apply_index_step(argparse.Namespace(reindex=False), store, None)
    assert f"athenaeum reindex --path {tmp_path}" in capsys.readouterr().err
