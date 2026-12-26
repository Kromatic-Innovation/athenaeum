# SPDX-License-Identifier: Apache-2.0
"""``TrustPolicyConformanceTests`` passes a good policy and fails each wrong one.

athenaeum#4176. Every check has a deliberately wrong policy, so a check that can
no longer fail is noticed.
"""

from __future__ import annotations

import ast
import inspect
import itertools
import re
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from athenaeum import trust_policy_conformance
from athenaeum.trust_policy import Note, SourceAnswer, TrustPolicy
from athenaeum.trust_policy_conformance import TrustPolicyConformanceTests


class _Good:
    """Has an opinion on some questions, and none on others."""

    interface_version = 1

    def compare(self, q: Any) -> Any:
        if q.existing is None:
            return None
        relation = "outranks" if q.operation == "set" else "incomparable"
        # Not athenaeum's class: answers are read by attribute name.
        return SimpleNamespace(relation=relation, reason="r" * 200)

    def recall_notes(self, q: Any) -> Any:
        return {hit.page_uid: [Note("l" * 30, "v" * 80)] * 4 for hit in q.hits[:1]}

    def suggest_answerers(self, q: Any) -> Any:
        return tuple(reversed(q.candidates))


class TestGoodPolicy(TrustPolicyConformanceTests):
    def make_policy(self) -> Any:
        return _Good()


class TestPolicyWithOneMethod(TrustPolicyConformanceTests):
    def make_policy(self) -> Any:
        return SimpleNamespace(interface_version=1, suggest_answerers=lambda q: [])


class TestPolicyWithNoOpinion(TrustPolicyConformanceTests):
    def make_policy(self) -> Any:
        return SimpleNamespace(
            interface_version=1,
            compare=lambda q: None,
            recall_notes=lambda q: None,
            suggest_answerers=lambda q: None,
        )


def _failing_checks(policy: Any) -> set[str]:
    class Suite(TrustPolicyConformanceTests):
        def make_policy(self) -> Any:
            return policy

    failed = set()
    for name, _ in inspect.getmembers(Suite, inspect.isfunction):
        if name.startswith("test_"):
            try:
                getattr(Suite(), name)()
            except AssertionError:
                failed.add(name)
    return failed


def _with(**methods: Any) -> Any:
    """The good policy with some attributes replaced."""
    policy = _Good()
    for name, value in methods.items():
        setattr(policy, name, value)
    return policy


def _answers(relation: Any = "equal", reason: Any = "same rank") -> Any:
    return _with(compare=lambda q: SimpleNamespace(relation=relation, reason=reason))


def _notes(notes: Any, uid: str = "page-1") -> Any:
    return _with(recall_notes=lambda q: {uid: notes} if q.hits else {})


def _changes_its_mind() -> Any:
    counter = itertools.count()
    return _with(compare=lambda q: SourceAnswer("equal", f"answer {next(counter)}"))


def _changes_the_question(q: Any) -> None:
    if isinstance(q.incoming, dict):
        q.incoming["ref"] = "changed"


class _OnlyStubs(TrustPolicy):
    interface_version = 1


_VERSION = "test_interface_version_is_supported"
_PRESENT = "test_at_least_one_method_is_present"
_SHAPE = "test_compare_answers_in_the_agreed_shape"
_REPEATS = "test_compare_repeats_its_answer"
_UNCHANGED = "test_compare_leaves_the_question_as_it_was"
_NOTES = "test_recall_notes_keep_the_limits"
_ANSWERERS = "test_suggested_answerers_are_candidates"

_WRONG: list[tuple[str, Any, str]] = [
    ("no version", SimpleNamespace(compare=lambda q: None), _VERSION),
    ("text version", _with(interface_version="1"), _VERSION),
    ("bool version", _with(interface_version=True), _VERSION),
    ("unsupported version", _with(interface_version=2), _VERSION),
    ("no method", SimpleNamespace(interface_version=1), _PRESENT),
    ("only inherited stubs", _OnlyStubs(), _PRESENT),
    ("unknown relation", _answers(relation="better"), _SHAPE),
    ("no reason", _answers(reason=None), _SHAPE),
    ("long reason", _answers(reason="r" * 201), _SHAPE),
    ("two-line reason", _answers(reason="one\ntwo"), _SHAPE),
    ("changing answer", _changes_its_mind(), _REPEATS),
    ("changed question", _with(compare=_changes_the_question), _UNCHANGED),
    ("notes not a mapping", _with(recall_notes=lambda q: []), _NOTES),
    ("notes for a stranger", _notes([Note("l", "v")], uid="page-9"), _NOTES),
    ("five notes", _notes([Note("l", "v")] * 5), _NOTES),
    ("notes as text", _notes("note"), _NOTES),
    ("long label", _notes([Note("l" * 31, "v")]), _NOTES),
    ("long value", _notes([Note("l", "v" * 81)]), _NOTES),
    ("two-line value", _notes([Note("l", "one\ntwo")]), _NOTES),
    ("stranger", _with(suggest_answerers=lambda q: ["person:eve"]), _ANSWERERS),
    ("repeated", _with(suggest_answerers=lambda q: [*q.candidates, *q.candidates]), _ANSWERERS),
    ("one name as text", _with(suggest_answerers=lambda q: "person:dana"), _ANSWERERS),
]


@pytest.mark.parametrize(
    ("policy", "check"), [row[1:] for row in _WRONG], ids=[row[0] for row in _WRONG]
)
def test_a_wrong_policy_fails_its_check_and_no_other(policy: Any, check: str) -> None:
    assert _failing_checks(policy) == {check}


def test_every_check_has_a_wrong_policy() -> None:
    checks = {name for name in dir(TrustPolicyConformanceTests) if name.startswith("test_")}
    assert {check for _, _, check in _WRONG} == checks


def test_the_default_questions_cover_the_required_cases() -> None:
    questions = TrustPolicyConformanceTests().source_questions()
    assert {q.operation for q in questions} == {"set", "remove"}
    assert {q.engine_outcome for q in questions} == {"apply", "defer", "escalate"}
    assert {q.dry_run for q in questions} == {True, False}
    for name in ("existing", "entity_type", "reference"):
        assert {getattr(q, name) is None for q in questions} == {True, False}, name


def test_the_suite_imports_no_pytest() -> None:
    tree = ast.parse(inspect.getsource(trust_policy_conformance))
    modules = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    modules |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert {m for m in modules if m and m.startswith("athenaeum")} == {"athenaeum.trust_policy"}
    assert "pytest" not in modules


def test_the_documented_example_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The two Python blocks of ``docs/extending/trust-policy.md``, run as written."""
    page = Path(__file__).resolve().parent.parent / "docs" / "extending" / "trust-policy.md"
    policy_code, suite_code = re.findall(
        r"```python\n(.*?)```", page.read_text(encoding="utf-8"), re.S
    )
    module = ModuleType("field_stewards")
    exec(policy_code, module.__dict__)
    monkeypatch.setitem(sys.modules, "field_stewards", module)
    namespace: dict[str, Any] = {}
    exec(suite_code, namespace)
    suite = namespace["TestFieldStewards"]()
    names = [name for name in dir(suite) if name.startswith("test_")]
    assert len(names) == 7
    for name in names:
        getattr(suite, name)()
    policy = suite.make_policy()
    answers = [policy.compare(q) for q in suite.source_questions()]
    assert {a.relation for a in answers if a} == {"outranks", "incomparable"}
    assert None in answers
