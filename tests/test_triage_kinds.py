# SPDX-License-Identifier: Apache-2.0
"""The kind of a queue item and the class of an answer to it (athenaeum#4353).

Every item is raised by the engine's own producer and read back through the
decision listing.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from athenaeum import storage
from athenaeum.answers import parse_pending_questions, raise_pending_question, resolve_by_id
from athenaeum.comparator import CompareOutcome, page_from_text
from athenaeum.comparator_answers import apply_comparator_answer
from athenaeum.decisions import list_pending_decisions
from athenaeum.merge_resolution import resolve_merge
from athenaeum.pending_merges import parse_pending_merges, write_pending_merge
from athenaeum.request_context import RequestContext
from athenaeum.storage import RunLock
from athenaeum.tiers import gate_create_name_classifications, tier4_escalate
from athenaeum.triage_kinds import KINDS, answer_class, item_kind
from athenaeum.verdict_effects import (
    apply_propose_merge_effect,
    apply_verdict_effect,
    build_coordinate_request,
    queue_coordinate_batch,
)
from tests.conftest import init_git_repo
from tests.test_create_name_gate_1173 import _classified


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = tmp_path / "knowledge"
    (path / "wiki").mkdir(parents=True)
    (path / "raw").mkdir()
    return path


@pytest.fixture
def kstore(root: Path) -> Iterator[Any]:
    with storage.acting_as(RequestContext.system("cli")):
        facade = storage.open_facade({"storage": {"history": "none"}}, root, create=True)
        try:
            yield facade
        finally:
            with contextlib.suppress(AttributeError):
                facade.close()


def _write(root: Path, slug: str, extra: str = "", body: str = "Invented note.") -> Path:
    path = root / "wiki" / f"{slug}.md"
    path.write_text(
        f"---\nname: {slug}\nuid: u-{slug}\ntype: concept\n{extra}---\n{body}\n",
        encoding="utf-8",
    )
    return path


def _pair(root: Path) -> list[Any]:
    paths = [_write(root, s) for s in ("alpha", "beta")]
    return [page_from_text(p.stem, p.read_text(encoding="utf-8")) for p in paths]


def _effect(root: Path, kstore: Any, **outcome: Any) -> None:
    apply_verdict_effect(*_pair(root), CompareOutcome(**outcome), store=kstore)


def _coordinate(root: Path, kstore: Any) -> None:
    pages = _pair(root)
    request = build_coordinate_request(
        *pages, CompareOutcome(verdict="underdetermined", missing=["subject"])
    )
    queue_coordinate_batch(
        [{"pair_key": "alpha+beta", "request": request, "conflict_type": "ambiguous"}],
        store=kstore,
        config=None,
    )


def _merge(root: Path, kstore: Any) -> None:
    pages = [_write(root, s) for s in ("alpha", "beta")]
    write_pending_merge(
        root / "wiki" / "_pending_merges.md",
        store=kstore,
        merge_target_name="alpha+beta",
        sources=[str(p) for p in pages],
        rationale="similar",
        draft_merged_body="merged\n",
        confidence=0.9,
    )


def _contradiction(root: Path, kstore: Any) -> None:
    _effect(root, kstore, verdict="contradiction", conflicting_passages=["Invented note."])


def _direction(root: Path, kstore: Any) -> None:
    _effect(root, kstore, verdict="specialization", separator=["scope"])


def _direction_to_confirm(root: Path, kstore: Any) -> None:
    _effect(root, kstore, verdict="specialization", specific_side="a")


def _fold(root: Path, kstore: Any) -> None:
    _effect(root, kstore, verdict="duplicate")


def _propose_merge(root: Path, kstore: Any) -> None:
    apply_propose_merge_effect(*_pair(root), store=kstore)


def _widen(root: Path, kstore: Any) -> None:
    target = _write(root, "canonical", "claimed_scope: work/invented\n")
    sources = [
        _write(root, f"old-{i}", f"memory_class: {value}\n")
        for i, value in enumerate(("guideline", "fact"))
    ]
    init_git_repo(root / "wiki")
    merges = root / "wiki" / "_pending_merges.md"
    write_pending_merge(
        merges,
        store=kstore,
        merge_target_name=target.stem,
        sources=[str(s) for s in sources],
        rationale="athenaeum#1577 qualified-name scan: same qualified name",
        draft_merged_body="NEW BODY\n",
        confidence=0.9,
        write_kind="fold-into-existing",
    )
    result = resolve_merge(merges, parse_pending_merges(merges)[0].id, "approve", store=kstore)
    assert result["error_code"] == "fold_widen_impossible"


def _short_name(root: Path, kstore: Any) -> None:
    outcome = gate_create_name_classifications(
        [_classified("develop")], "raw/ref.md", "Something about develop happened."
    )
    tier4_escalate(
        list(outcome.escalations), root / "wiki" / "_pending_questions.md", store=kstore
    )


def _agent_raised(root: Path, kstore: Any) -> None:
    raise_pending_question(
        root / "wiki" / "_pending_questions.md",
        "Which office does the invented cooperative use?",
        "Two notes disagree.",
    )


def _confirmation(root: Path, kstore: Any) -> None:
    raise_pending_question(
        root / "wiki" / "_pending_questions.md",
        "",
        "",
        kind="confirmation",
        raiser="agent",
        repo="athenaeum",
        issue_ref="1",
        narrowed_scope="true",
        implemented_behavior="did X",
        alternative="could have done Y",
    )


def _raised(root: Path, kstore: Any, raise_it: Callable[[Path, Any], None], of: str) -> Any:
    raise_it(root, kstore)
    return next(d for d in list_pending_decisions(kstore) if d["type"] == of)


CASES = [
    (_coordinate, "coordinate", "coordinate"),
    (_merge, "merge", "merge"),
    (_contradiction, "question", "question-contradiction"),
    (_direction, "question", "question-direction"),
    (_direction_to_confirm, "question", "question-direction"),
    (_fold, "question", "question-fold"),
    (_widen, "question", "question-widen"),
    (_short_name, "question", "question-short-name"),
    (_propose_merge, "question", "question-other"),
    (_agent_raised, "question", "question-other"),
    (_confirmation, "confirmation", None),
]


@pytest.mark.parametrize(
    ("raise_it", "of", "kind"), CASES, ids=[c[0].__name__.strip("_") for c in CASES]
)
def test_kind_of_an_item_the_engine_raised(
    root: Path, kstore: Any, raise_it: Callable[[Path, Any], None], of: str, kind: str | None
) -> None:
    assert item_kind(_raised(root, kstore, raise_it, of)) == kind


def test_the_table_covers_the_closed_list() -> None:
    assert {kind for _, _, kind in CASES if kind} == set(KINDS)


def _values(dimension: str, a: str | None = None, b: str | None = None) -> str:
    sides = {k: v for k, v in (("alpha", a), ("beta", b)) if v is not None}
    return json.dumps({"answers": [{"pair": "alpha+beta", "dimensions": {dimension: sides}}]})


ANSWERS = [
    (_coordinate, "coordinate", _values("subject", "x", "y"), "apart"),
    (_coordinate, "coordinate", _values("subject", "x", "x"), "same"),
    (_coordinate, "coordinate", _values("subject", "x"), "same"),
    (_coordinate, "coordinate", _values("scope", "work/a", "work/b"), "apart"),
    (_coordinate, "coordinate", _values("scope", "work", "work/b"), "same"),
    (_coordinate, "coordinate", " Dismiss ", "dismiss"),
    (_coordinate, "coordinate", "not json", None),
    (_coordinate, "coordinate", '{"answers": []}', None),
    (_coordinate, "coordinate", _values("no-such-dimension", "x", "y"), None),
    (_coordinate, "coordinate", _values("subject", "x", "y").replace("alpha+beta", "c+d"), None),
    (_merge, "merge", "Approve", "approve"),
    (_merge, "merge", "approve-drop-values", "approve"),
    (_merge, "merge", "reject", "reject"),
    (_merge, "merge", "attach-as-subpage", "attach-as-subpage"),
    (_merge, "merge", "already-merged", "already-merged"),
    (_merge, "merge", "yes please", None),
    (_fold, "question", "approve", "approve"),
    (_fold, "question", "reject", "reject"),
    (_fold, "question", "no, keep both", None),
    (_fold, "question", "moot", "moot"),
    (_fold, "question", "perhaps", None),
    (_widen, "question", " `guideline` ", "pick"),
    (_widen, "question", "something else", None),
    (_short_name, "question", "dismiss", "dismiss"),
    (_short_name, "question", "0123456789abcdef", "same"),
    (_short_name, "question", "not sure yet", None),
    (_agent_raised, "question", "The north office.", None),
    (_confirmation, "confirmation", "approve", None),
]


@pytest.mark.parametrize(("raise_it", "of", "value", "expected"), ANSWERS)
def test_answer_class(
    root: Path,
    kstore: Any,
    raise_it: Callable[[Path, Any], None],
    of: str,
    value: str,
    expected: str | None,
) -> None:
    assert answer_class(_raised(root, kstore, raise_it, of), value) == expected


COMPARATOR = [
    (_contradiction, "no conflict", "no-conflict"),
    (_contradiction, "not a contradiction because the dates differ", "no-conflict"),
    (_contradiction, "A supersedes B", "supersedes"),
    (_contradiction, "side b supersedes side a.", "supersedes"),
    (_contradiction, "A supersedes B (decided_by: agent:x)", "supersedes"),
    (_contradiction, "moot", "moot"),
    (_contradiction, "A supersedes B only for contractors", None),
    (_contradiction, "A supersedes B\nbut not always", None),
    (_contradiction, "A", None),
    (_direction, "A", "side-a"),
    (_direction, "B is more specific", "side-b"),
    (_direction, "neither", "no-conflict"),
    (_direction, "A supersedes B", None),
    (_direction_to_confirm, "yes", "approve"),
    (_direction_to_confirm, "A", None),
]


@pytest.mark.parametrize(("raise_it", "value", "expected"), COMPARATOR)
def test_comparator_answer_class_agrees_with_the_applier(
    root: Path,
    kstore: Any,
    raise_it: Callable[[Path, Any], None],
    value: str,
    expected: str | None,
) -> None:
    item = _raised(root, kstore, raise_it, "question")
    assert answer_class(item, value) == expected

    pending = root / "wiki" / "_pending_questions.md"
    assert resolve_by_id(pending, item["id"], value)["ok"]
    [answered] = [q for q in parse_pending_questions(pending) if q.id == item["id"]]
    with RunLock(root) as lock:
        outcome, detail = apply_comparator_answer(
            answered, kstore, pending_path=pending, lock=lock
        )
    assert (outcome != "reword") == (expected is not None), (outcome, detail)
