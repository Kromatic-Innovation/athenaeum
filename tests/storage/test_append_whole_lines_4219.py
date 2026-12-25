# SPDX-License-Identifier: Apache-2.0
"""An append of whole lines starts a new line after a cut-off write (athenaeum#4219)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from athenaeum import (
    adapter_provenance,
    auto_apply_proposals,
    axiom_governance,
    calibration,
    decay_sweep,
    decision_budget,
    dimension_proposals,
    drops,
    entity_rename,
    erasure,
    page_recompile_plan,
    pii,
    pii_attribution,
    provenance,
    quarantine,
    raise_acceptance_ledger,
    raise_ledger,
    reasoning_tiers,
    receipt_sealers,
    relevance_policy_edit,
    resolution_claims,
    retraction_cascade,
    rule_proposals,
    schema_amendment_proposals,
    supersession,
    tier_movement_proposals,
    transcript_receipts,
    triage_recommendations,
    verdicts,
    wiki_write_guard,
)
from athenaeum.storage import StoreKey, append_file, dir_view, load_config
from athenaeum.storage import backend as contract
from athenaeum.storage.backend import Key
from athenaeum.storage.backends.files import FilesBackend
from athenaeum.storage.backends.git import GitBackend
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.filestore import FilesystemStore, append_line_durable
from tests.storage.test_dir_view import SentinelClassifier, facade, screening_config
from tests.storage.test_git_backend import init_repo
from tests.test_dimension_proposals import _drafted_knowledge_root, _shown

FRAGMENT = b'{"v": 1, "kind": "rej'
ROW = b'{"id": "after"}\n'
KEY = Key("ledgers", "_x.jsonl")


@pytest.fixture(params=["memory", "files", "git"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    if request.param == "memory":
        return MemoryBackend()
    if request.param == "files":
        return FilesBackend(tmp_path / "root")
    return GitBackend.open(init_repo(tmp_path / "repo"))


@pytest.mark.parametrize(
    ("before", "data", "after"),
    [
        (None, ROW, ROW),
        (b"", ROW, ROW),
        (b"a\n", ROW, b"a\n" + ROW),
        (FRAGMENT, ROW, FRAGMENT + b"\n" + ROW),
        (FRAGMENT, b"", FRAGMENT),
    ],
    ids=["missing", "empty", "terminated", "fragment", "no-data"],
)
def test_whole_lines_start_on_a_new_line(
    backend: Any, before: bytes | None, data: bytes, after: bytes
) -> None:
    if before is not None:
        contract.append(backend, KEY, before)
    contract.append(backend, KEY, data, whole_lines=True)
    assert backend.read(KEY) == after


def test_a_plain_append_adds_exactly_the_bytes_given(backend: Any) -> None:
    contract.append(backend, KEY, FRAGMENT)
    contract.append(backend, KEY, ROW)
    assert backend.read(KEY) == FRAGMENT + ROW


def test_a_backend_that_does_not_say_it_can_gets_the_plain_append(tmp_path: Path) -> None:
    class Older(MemoryBackend):
        appends_whole_lines = False

        def append(self, key: Key, data: bytes) -> None:  # type: ignore[override]
            super().append(key, data)

    older = Older()
    contract.append(older, KEY, FRAGMENT)
    contract.append(older, KEY, ROW, whole_lines=True)
    assert older.read(KEY) == FRAGMENT + ROW


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (None, ROW),
        (b"a\n", b"a\n" + ROW),
        (FRAGMENT, FRAGMENT + b"\n" + ROW),
    ],
    ids=["missing", "terminated", "fragment"],
)
def test_the_line_primitive_and_the_store_that_uses_it(
    tmp_path: Path, before: bytes | None, after: bytes
) -> None:
    store = FilesystemStore(tmp_path, {"wiki": tmp_path / "wiki"})
    direct = tmp_path / "direct.jsonl"
    through = tmp_path / "wiki" / "_x.jsonl"
    through.parent.mkdir()
    if before is not None:
        direct.write_bytes(before)
        through.write_bytes(before)
    append_line_durable(direct, ROW)
    store.append(StoreKey(surface="wiki", key="_x.jsonl"), ROW)
    assert direct.read_bytes() == after and through.read_bytes() == after


@pytest.mark.parametrize("classified", [False, True], ids=["plain", "screened"])
def test_the_facade_and_its_views(tmp_path: Path, classified: bool) -> None:
    kwargs = {"classifier": SentinelClassifier()} if classified else {}
    store = facade(tmp_path, screening_config(), **kwargs)
    for space, name, first, second in (
        (store.ledgers, "_drops.jsonl", b'{"id": "x"}', b'{"id": "a"}'),
        (store.pages, "log.md", b"x", b"a"),
    ):
        space.put(name, first)
        space.append(name, second)
        assert space.read(name) == first + second
        # written by hand: a classifier refuses to put a ledger holding a fragment
        (store.directory("wiki") / name).write_bytes(FRAGMENT)
        space.append(name, ROW, whole_lines=True)
        assert space.read(name) == FRAGMENT + b"\n" + ROW
    view = dir_view(store.directory("wiki"))
    (store.directory("wiki") / "_v.jsonl").write_bytes(FRAGMENT)
    view.files.append("_v.jsonl", ROW, whole_lines=True)
    append_file(store.directory("wiki") / "_v.jsonl", ROW, whole_lines=True)
    assert view.files.read("_v.jsonl") == FRAGMENT + b"\n" + ROW + ROW


@pytest.mark.parametrize("together", [False, True], ids=["fragment-committed", "same-commit"])
def test_a_git_backed_store_keeps_both(tmp_path: Path, together: bool) -> None:
    repo = init_repo(tmp_path / "kb")
    git_backend = GitBackend.open(repo)
    assert git_backend.history is not None
    contract.append(git_backend, KEY, ROW)
    contract.append(git_backend, KEY, FRAGMENT)
    if not together:
        git_backend.history.commit([KEY], "fragment")
    contract.append(git_backend, KEY, ROW, whole_lines=True)
    rev = git_backend.history.commit([KEY], "append")
    assert git_backend.history.read_at(KEY, rev) == ROW + FRAGMENT + b"\n" + ROW


@pytest.mark.parametrize("verdict", ["reject", "approve"])
def test_a_dimension_answer_after_a_fragment_takes_effect(
    tmp_path: Path, store: Any, verdict: str
) -> None:
    from athenaeum.decision_answers import apply_decision_answers, write_decision_answer

    root, _, _, decision = _drafted_knowledge_root(tmp_path, store)
    ledger = dimension_proposals.default_dimension_proposals_ledger_path(store)
    shown = _shown(store, "dimension-proposal", decision)
    with ledger.open("ab") as fh:
        fh.write(FRAGMENT)
    write_decision_answer(
        store,
        decision_id=decision,
        decision_type="dimension-proposal",
        shown_fingerprint=shown,
        verdict=verdict,
    )
    report = apply_decision_answers(store, config=load_config(root))
    assert report.applied == 1
    kinds = [r["kind"] for r in dimension_proposals.read_dimension_proposals_ledger(store)]
    assert kinds == ["proposal", verdict]
    assert dimension_proposals.list_pending_dimension_proposals(store) == []
    dimensions = load_config(root).get("dimensions", [])
    assert [d["origin"] for d in dimensions] == (
        [f"proposed:{decision}"] if verdict == "approve" else []
    )
    assert FRAGMENT + b"\n" in ledger.read_bytes()


Reader = Callable[[Any, Path], object]

# Every reader of a ledger these appends write. Each is given a file whose middle
# line is a fragment.
AT_PATH: dict[str, Reader] = {
    "tier-movement": lambda s, p: tier_movement_proposals.read_tier_movement_proposals_ledger(
        s, ledger_path=p
    ),
    "rule-proposals": lambda s, p: rule_proposals.read_rule_proposals_ledger(s, ledger_path=p),
    "retraction": lambda s, p: retraction_cascade.read_retraction_reviews(s, review_path=p),
    "schema-amendment": lambda s, p: (
        schema_amendment_proposals.read_schema_amendment_proposals_ledger(s, ledger_path=p)
    ),
    "auto-apply": lambda s, p: auto_apply_proposals.read_auto_apply_proposals_ledger(
        s, ledger_path=p
    ),
    "dimension": lambda s, p: dimension_proposals.read_dimension_proposals_ledger(s, ledger_path=p),
    "resolution-claims": lambda s, p: resolution_claims.read_resolution_claims(s, claims_path=p),
    "calibration": lambda s, p: calibration.read_calibration_ledger(s, ledger_path=p),
    "reasoning-tiers": lambda s, p: reasoning_tiers.read_reasoning_tier_decisions(s, log_path=p),
    "axiom": lambda s, p: axiom_governance.read_axiom_ledger(s, ledger_path=p),
    "merge-provenance": lambda s, p: provenance.read_merge_provenance(p.parent, provenance_path=p),
    "recompile": lambda s, p: page_recompile_plan.read_page_recompile_ledger(s, ledger_path=p),
    "relevance-edit": lambda s, p: relevance_policy_edit._read_jsonl(p),
    "attribution": lambda s, p: pii_attribution.read_attribution_memo(p),
    "rename": lambda s, p: entity_rename.read_rename_provenance(s, provenance_path=p),
    "budget": lambda s, p: decision_budget.read_decision_budget_events(s, events_path=p),
    "pii": lambda s, p: pii._read_jsonl(p),
    "receipts": lambda s, p: transcript_receipts._parse_jsonl_text(p.read_text()),
    "seals": lambda s, p: receipt_sealers._read_jsonl_tolerant(s, p.name),
}
BY_NAME: dict[str, tuple[str, Callable[[Any], object]]] = {
    "supersession": ("", supersession.read_supersession_records),
    "drops": (drops.DROP_LEDGER_FILENAME, lambda s: list(drops.iter_drops(s))),
    "raise": (raise_ledger.RAISE_LEDGER_FILENAME, raise_ledger.read_raise_ledger),
    "acceptance": (
        raise_acceptance_ledger.ACCEPTANCE_LEDGER_FILENAME,
        lambda s: list(raise_acceptance_ledger.iter_rows(s)),
    ),
    "triage": (
        triage_recommendations.RECOMMENDATIONS_FILENAME,
        triage_recommendations.read_recommendations,
    ),
    "sweep": (decay_sweep.SWEEP_LEDGER_FILENAME, decay_sweep.read_sweep_ledger),
    "quarantine": ("", lambda s: quarantine.read_quarantine_ledger(s)),
    "adapter": (
        adapter_provenance.PROVENANCE_LEDGER_FILENAME,
        adapter_provenance.read_adapter_provenance,
    ),
    "redaction": ("", lambda s: erasure.read_redaction_ledger(store=s)),
    "type-rejected": ("", wiki_write_guard.list_type_rejected),
    "verdicts": ("", lambda s: list(verdicts.iter_live_entries(s))),
    "verdict-history": ("", verdicts.read_history_entries),
}
LINES = b'{"v": 1, "id": "a"}\n' + FRAGMENT + b'\n{"v": 1, "id": "b"}\n'


@pytest.mark.parametrize("reader", sorted(AT_PATH))
def test_a_reader_given_a_path_passes_a_fragment(store: Any, reader: str) -> None:
    path = store.directory("wiki") / "_x.jsonl"
    dir_view(path.parent).files.put(path.name, LINES)
    AT_PATH[reader](store, path)  # no raise: what it cannot parse it skips


@pytest.mark.parametrize("reader", sorted(BY_NAME))
def test_a_reader_of_a_fixed_name_passes_a_fragment(store: Any, reader: str) -> None:
    name, read = BY_NAME[reader]
    if name:
        dir_view(store.directory("wiki")).files.put(name, LINES)
    read(store)


@pytest.mark.parametrize(
    ("partition", "lines"),
    [(ROW, 1), (ROW + FRAGMENT, 2), (FRAGMENT, 1)],
    ids=["terminated", "after-a-row", "alone"],
)
def test_the_receipt_line_count_includes_a_fragment(
    store: Any, partition: bytes, lines: int
) -> None:
    """A seal range counts physical lines, and the next append ends the fragment."""
    name = f"{transcript_receipts.RECEIPTS_DIRNAME}/2026-12.jsonl"
    dir_view(store.directory("wiki")).files.put(name, partition)
    run = transcript_receipts.ReceiptRun(store)
    transcript_receipts.append_ledger_bytes(store, name, ROW)
    path = store.directory("wiki") / name
    assert path.read_bytes().count(b"\n") == lines + 1
    assert run._line_counts[path] == lines
