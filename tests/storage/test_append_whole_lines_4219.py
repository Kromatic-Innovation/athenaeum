# SPDX-License-Identifier: Apache-2.0
"""An append of whole lines starts a new line after a cut-off write (athenaeum#4219)."""

from __future__ import annotations

import ast
import gc
import json
import os
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import (
    access,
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
    fingerprint,
    merge_provenance,
    page_recompile_plan,
    pii,
    pii_attribution,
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
    triage_agreement,
    triage_recommendations,
    verdicts,
    wiki_write_guard,
)
from athenaeum.pii_verdicts import load_is_pii_values, lookup_is_pii_verdict, record_is_pii
from athenaeum.request_context import acting_as
from athenaeum.storage import StoreKey, append_file, dir_view, load_config, open_facade
from athenaeum.storage import backend as contract
from athenaeum.storage.backend import Key
from athenaeum.storage.backends.files import FilesBackend
from athenaeum.storage.backends.git import GitBackend
from athenaeum.storage.backends.memory import MemoryBackend
from athenaeum.storage.filestore import FilesystemStore, append_line_durable
from tests.storage.test_dir_view import SentinelClassifier, facade, screening_config
from tests.storage.test_git_backend import init_repo
from tests.test_dimension_proposals import _drafted_knowledge_root, _shown
from tests.test_pii_verdicts import _off_corpus_config, _wiki_store
from tests.test_pii_verdicts import _store as _root_store
from tests.test_raise_acceptance_ledger import MID
from tests.test_raise_ledger import ORIGIN, RID, RID2, TARGET
from tests.test_raise_ledger import _row as raise_row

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


def _plain(row_id: str) -> dict[str, Any]:
    return {"v": 1, "id": row_id}


def _agreement(row_id: str) -> dict[str, Any]:
    return triage_agreement.agreement_row(
        at="2026-12-27T00:00:00Z",
        source=triage_agreement.SOURCE_LABELS,
        decision_id=row_id,
        kind="merge",
        researcher_version="v",
        outcome=triage_agreement.AGREE,
        answered_at="2026-12-26T00:00:00Z",
        seen_before_answering=False,
        names_a_person=True,
    )


def _named(field: str, **more: Any) -> Callable[[str], dict[str, Any]]:
    return lambda row_id: {**more, field: row_id}


def _raise_row(row_id: str) -> dict[str, Any]:
    return raise_row(raise_id=_RAISE_IDS[row_id])


def _acceptance_row(row_id: str) -> dict[str, Any]:
    return {
        "ts": "2026-11-18T09:30:00Z",
        "disposition": "held",
        "kind": "raise",
        "raise_id": _RAISE_IDS[row_id],
        "message_id": MID,
        "seq": 1,
        "origin": ORIGIN,
        "target": TARGET,
        "proposer": {"iss": "i", "sub": "s"},
        "location": "bench",
    }


_RAISE_IDS = {"first-row": RID, "last-row": RID2}

# Every reader of a ledger these appends write. Each is given two valid records with a
# fragment on the line between them, and must return both.
AT_PATH: dict[str, tuple[Callable[[str], dict[str, Any]], Reader]] = {
    name: (_plain, read)
    for name, read in {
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
        "dimension": lambda s, p: dimension_proposals.read_dimension_proposals_ledger(
            s, ledger_path=p
        ),
        "resolution-claims": lambda s, p: resolution_claims.read_resolution_claims(
            s, claims_path=p
        ),
        "calibration": lambda s, p: calibration.read_calibration_ledger(s, ledger_path=p),
        "reasoning-tiers": lambda s, p: reasoning_tiers.read_reasoning_tier_decisions(
            s, log_path=p
        ),
        "axiom": lambda s, p: axiom_governance.read_axiom_ledger(s, ledger_path=p),
        "merge-provenance": lambda s, p: merge_provenance.read_merge_provenance(
            p.parent, provenance_path=p
        ),
        "recompile": lambda s, p: page_recompile_plan.read_page_recompile_ledger(s, ledger_path=p),
        "relevance-edit": lambda s, p: relevance_policy_edit._read_jsonl(p),
        "rename": lambda s, p: entity_rename.read_rename_provenance(s, provenance_path=p),
        "pii": lambda s, p: pii._read_jsonl(p),
        "receipts": lambda s, p: transcript_receipts._parse_jsonl_text(p.read_text()),
        "seals": lambda s, p: receipt_sealers._read_jsonl_tolerant(s, p.name),
    }.items()
}
AT_PATH["budget"] = (
    _named("decision_id"),
    lambda s, p: decision_budget.read_decision_budget_events(s, events_path=p),
)
AT_PATH["attribution"] = (
    _named("key", verdict=pii_attribution.JUDGEMENT_VERDICTS[0]),
    lambda s, p: pii_attribution.read_attribution_memo(p),
)

BY_NAME: dict[str, tuple[str, Callable[[str], dict[str, Any]], Callable[[Any], object]]] = {
    "supersession": (
        supersession.SUPERSESSION_LEDGER_NAME,
        _plain,
        supersession.read_supersession_records,
    ),
    "drops": (drops.DROP_LEDGER_FILENAME, _named("raw_ref"), lambda s: list(drops.iter_drops(s))),
    "raise": (
        raise_ledger.RAISE_LEDGER_FILENAME,
        _raise_row,
        lambda s: raise_ledger.read_raise_ledger(s)[0],  # the rows, not the malformed lines
    ),
    "acceptance": (
        raise_acceptance_ledger.ACCEPTANCE_LEDGER_FILENAME,
        _acceptance_row,
        lambda s: list(raise_acceptance_ledger.iter_rows(s)),
    ),
    "triage": (
        triage_recommendations.RECOMMENDATIONS_FILENAME,
        _plain,
        triage_recommendations.read_recommendations,
    ),
    "agreement": (
        triage_agreement.AGREEMENT_FILENAME,
        _agreement,
        lambda s: triage_agreement.read_evidence(s).rows,
    ),
    "sweep": (decay_sweep.SWEEP_LEDGER_FILENAME, _plain, decay_sweep.read_sweep_ledger),
    "quarantine": (
        quarantine.QUARANTINE_LEDGER_FILENAME,
        _plain,
        lambda s: quarantine.read_quarantine_ledger(s),
    ),
    "adapter": (
        adapter_provenance.PROVENANCE_LEDGER_FILENAME,
        _plain,
        adapter_provenance.read_adapter_provenance,
    ),
    "redaction": (
        erasure.REDACTION_LEDGER_FILENAME,
        _plain,
        lambda s: erasure.read_redaction_ledger(store=s),
    ),
    "type-rejected": (
        wiki_write_guard.TYPE_REJECTED_LEDGER_NAME,
        _plain,
        wiki_write_guard.list_type_rejected,
    ),
    "verdicts": (
        f"{verdicts.LEDGER_DIRNAME}/2026-12.jsonl",
        _named("pair", verdict="distinct"),
        lambda s: list(verdicts.iter_live_entries(s)),
    ),
    "verdict-history": (
        f"{verdicts.LEDGER_DIRNAME}/{verdicts.HISTORY_FILENAME}",
        _named("pair", verdict="distinct"),
        verdicts.read_history_entries,
    ),
}


def _around_a_fragment(record: Callable[[str], dict[str, Any]]) -> bytes:
    first, last = (json.dumps(record(i)).encode() for i in ("first-row", "last-row"))
    return first + b"\n" + FRAGMENT + b"\n" + last + b"\n"


def _assert_both(record: Callable[[str], dict[str, Any]], found: object) -> None:
    marks = (RID, RID2) if record in (_raise_row, _acceptance_row) else ("first-row", "last-row")
    text = repr(found)
    assert marks[0] in text
    assert marks[1] in text


@pytest.mark.parametrize("reader", sorted(AT_PATH))
def test_a_reader_given_a_path_passes_a_fragment(store: Any, reader: str) -> None:
    record, read = AT_PATH[reader]
    path = store.directory("wiki") / "_x.jsonl"
    dir_view(path.parent).files.put(path.name, _around_a_fragment(record))
    _assert_both(record, read(store, path))


@pytest.mark.parametrize("reader", sorted(BY_NAME))
def test_a_reader_of_a_fixed_name_passes_a_fragment(store: Any, reader: str) -> None:
    name, record, read = BY_NAME[reader]
    dir_view(store.directory("wiki")).files.put(name, _around_a_fragment(record))
    _assert_both(record, read(store))


def test_a_verdict_after_a_fragment_is_still_found(tmp_path: Path) -> None:
    config = _off_corpus_config(tmp_path / "off-corpus")
    (tmp_path / "kb" / "wiki").mkdir(parents=True)
    store = _root_store(tmp_path / "kb")
    first = dict(page_id="p1", value="a@example.org", decided_by="t", at="2026-12-01")
    assert record_is_pii(store=store, config=config, **first)["ok"] is True
    (shard,) = (tmp_path / "off-corpus").rglob("*.jsonl")
    with shard.open("ab") as fh:
        fh.write(b'{"pair": "cut \xc3')  # cut inside a character, with no newline
    second = dict(page_id="p2", value="b@example.org", decided_by="t", at="2026-12-02")
    assert record_is_pii(store=store, config=config, **second)["ok"] is True
    for kept in (first, second):
        found = lookup_is_pii_verdict(
            page_id=kept["page_id"], value=kept["value"], config=config, store=store
        )
        assert found is not None


@pytest.mark.parametrize(
    "bad",
    [
        b"[1]",
        b'{"verdict": "is-pii", "separator": 1}',
        b'{"verdict": "is-pii", "schema_version": 1e999}',
        b'{"verdict": "is-pii", "separator": [{}]}',
        b"[" * 100_000,
    ],
    ids=["list", "separator-not-a-list", "overflow", "separator-object", "deep"],
)
def test_a_verdict_after_a_line_of_the_wrong_shape_is_still_found(
    tmp_path: Path, bad: bytes
) -> None:
    config = _off_corpus_config(tmp_path / "off-corpus")
    (tmp_path / "kb" / "wiki").mkdir(parents=True)
    store = _root_store(tmp_path / "kb")
    first = dict(page_id="p1", value="a@example.org", decided_by="t", at="2026-12-01")
    assert record_is_pii(store=store, config=config, **first)["ok"] is True
    (shard,) = (tmp_path / "off-corpus").rglob("*.jsonl")
    written = shard.read_bytes()
    shard.write_bytes(bad + b"\n" + written)
    found = lookup_is_pii_verdict(page_id="p1", value="a@example.org", config=config, store=store)
    values = load_is_pii_values(store, config=config)
    shard.write_bytes(written)  # the suite's teardown guard parses every file left behind
    assert found is not None
    assert values == {"a@example.org"}


def test_a_resolution_after_a_cut_character_is_still_read(tmp_path: Path) -> None:
    store = _wiki_store(tmp_path / "wiki")
    path = fingerprint._cache_path(store)
    row = json.dumps({"fingerprint": "f1", "note": "caf\u00e9"}, ensure_ascii=False)
    dir_view(path.parent).files.put(
        path.name, b'{"note": "\xc3\n[1]\n' + row.encode("utf-8") + b"\n"
    )
    assert list(fingerprint.load_resolved_records(store)) == ["f1"]


def test_a_short_write_still_lands_the_whole_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, bytes(data[:3])))
    append_line_durable(tmp_path / "x.jsonl", ROW)
    assert (tmp_path / "x.jsonl").read_bytes() == ROW


@pytest.mark.parametrize("through", ["facade", "view"])
def test_a_raw_file_appended_after_a_fragment_stays_adopted(tmp_path: Path, through: str) -> None:
    with acting_as(access.context.cli()), access.authorizing():
        store = facade(tmp_path, screening_config(), classifier=SentinelClassifier())
        store.raw.put("s/n.jsonl", FRAGMENT)
        if through == "facade":
            store.raw.append("s/n.jsonl", ROW, whole_lines=True)
        else:
            view = dir_view(tmp_path / "knowledge" / "raw")
            view.files.append("s/n.jsonl", ROW, whole_lines=True)
        assert store.raw.read("s/n.jsonl").endswith(FRAGMENT + b"\n" + ROW)
        assert store.raw.unadopted() == []


def test_a_view_of_a_memory_store_starts_a_new_line(tmp_path: Path) -> None:
    token = tmp_path / "token"
    # Held: a memory store's objects go with its facade, and a view of a dropped one
    # opens it again, empty.
    store = open_facade({"storage": {"backend": "memory", "history": "none"}}, token, create=True)
    files = dir_view(token / "wiki").files
    files.put("_x.jsonl", FRAGMENT)
    gc.collect()  # a collection at any point must not take the store
    files.append("_x.jsonl", ROW, whole_lines=True)
    gc.collect()
    assert files.read("_x.jsonl") == FRAGMENT + b"\n" + ROW
    del store


# -- every call site says whether it appends whole lines ----------------------------

_SRC = Path(__file__).resolve().parents[2] / "src" / "athenaeum"
_CORE = {
    "storage/backend.py",
    "storage/conformance.py",
    "storage/facade.py",
    "storage/filestore.py",
    "storage/local.py",
    "storage/wiki_dir.py",
}
#: Appends that need no ``whole_lines``, each with its reason.
_WITHOUT_KEYWORD = {
    ("quarantine.py", "_StoreOps.append_ledger"): "Store.append appends a line",
    ("storage/off_corpus_route.py", "append_erasure_class_ledger"): "Store.append appends a line",
    ("storage/off_corpus_route.py", "append_erasure_class_verdict"): "Store.append appends a line",
}


def _storage_appends(node: ast.AST, inside: tuple[str, ...] = ()) -> Iterator[tuple[str, bool]]:
    """``(function, has the keyword)`` of each storage append below *node*.

    A storage append names the object and the bytes; ``list.append`` takes one argument.
    """
    for child in ast.iter_child_nodes(node):
        named = isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        if isinstance(child, ast.Call):
            func = child.func
            method = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            arguments = len(child.args) + len(child.keywords)
            if (method == "append" and arguments >= 2) or method == "append_file":
                yield ".".join(inside), any(k.arg == "whole_lines" for k in child.keywords)
        yield from _storage_appends(child, (*inside, child.name) if named else inside)


def test_every_storage_append_outside_the_core_says_whole_lines() -> None:
    without: set[tuple[str, str]] = set()
    with_keyword = 0
    for path in sorted(_SRC.rglob("*.py")):
        rel = path.relative_to(_SRC).as_posix()
        if rel in _CORE or rel.startswith("storage/backends/"):
            continue
        for function, has in _storage_appends(ast.parse(path.read_text(encoding="utf-8"))):
            if has:
                with_keyword += 1
            else:
                without.add((rel, function))
    assert without == set(_WITHOUT_KEYWORD)
    assert with_keyword > 40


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
