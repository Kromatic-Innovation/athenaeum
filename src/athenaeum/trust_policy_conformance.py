# SPDX-License-Identifier: Apache-2.0
"""The trust-policy conformance suite.

:class:`TrustPolicyConformanceTests` holds the contract every
:class:`~athenaeum.trust_policy.TrustPolicy` must meet. A test module subclasses
it and supplies :meth:`~TrustPolicyConformanceTests.make_policy`::

    class TestMyPolicy(TrustPolicyConformanceTests):
        def make_policy(self):
            return factory({"stewards": [...]})

A policy may have opinions only on its own fields. Its author then overrides
:meth:`~TrustPolicyConformanceTests.source_questions` to ask about those.

Layering: tier 2, policy. Standard library and :mod:`athenaeum.trust_policy`
only. It does not import pytest: the checks are plain ``assert`` statements.
"""

from __future__ import annotations

import copy
import itertools
import time
from collections.abc import Mapping, Sequence
from typing import Any

from athenaeum.trust_policy import (
    COMPARISON_RELATIONS,
    MAX_LABEL_CHARS,
    MAX_NOTES_PER_PAGE,
    MAX_REASON_CHARS,
    MAX_VALUE_CHARS,
    POLICY_METHODS,
    SUPPORTED_INTERFACE_VERSIONS,
    AnswererQuestion,
    RecallHit,
    RecallQuestion,
    SourceQuestion,
    implemented_methods,
)

__all__ = ["TrustPolicyConformanceTests"]


def _assert_line(what: str, text: Any, limit: int) -> None:
    """*text* is one line, not empty, of at most *limit* characters."""
    assert isinstance(text, str), f"{what} must be a string, got {type(text).__name__}"
    assert text.splitlines() == [text], f"{what} must be one line, got {text!r}"
    assert len(text) <= limit, f"{what} has {len(text)} characters, the limit is {limit}"


def _is_list(value: Any) -> bool:
    """A sequence of items: a bare string is one item, not a sequence of them."""
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


class TrustPolicyConformanceTests:
    """The contract. Subclass and implement :meth:`make_policy`."""

    def make_policy(self) -> Any:
        """A new policy to check."""
        raise NotImplementedError("supply make_policy() in the subclass")

    def source_questions(self) -> Sequence[SourceQuestion]:
        """The questions put to ``compare``.

        The default covers both operations, each engine decision, dry runs and
        not, sources written both ways, and every optional part missing.
        """
        mapping = {"type": "api", "ref": "crm"}
        subjects: tuple[tuple[str | dict[str, Any], str | dict[str, Any] | None, str | None], ...]
        subjects = (
            ("api:crm", "user:owner", "person"),
            (mapping, {"type": "user", "ref": "owner"}, "company"),
            ("user:owner", dict(mapping), None),
            ("api:crm", "api:crm", "person"),
            ("api:crm", None, "person"),
        )
        combinations = itertools.product(
            subjects, ("set", "remove"), ("apply", "defer", "escalate"), (False, True)
        )
        return [
            SourceQuestion(
                incoming=copy.deepcopy(incoming),
                existing=copy.deepcopy(existing),
                entity_type=entity_type,
                field="job_title",
                evidence_kind="unknown",
                operation=operation,
                page_uid="page-1",
                reference=None if dry_run else f"batch-1#{number}",
                engine_outcome=outcome,
                dry_run=dry_run,
            )
            for number, (
                (incoming, existing, entity_type),
                operation,
                outcome,
                dry_run,
            ) in enumerate(combinations)
        ]

    # -- the checks --------------------------------------------------------

    def test_interface_version_is_supported(self) -> None:
        version = getattr(self.make_policy(), "interface_version", None)
        assert isinstance(version, int) and not isinstance(version, bool), (
            f"interface_version must be an integer, got {version!r}"
        )
        assert version in SUPPORTED_INTERFACE_VERSIONS, (
            f"interface_version {version} is not one of {sorted(SUPPORTED_INTERFACE_VERSIONS)}"
        )

    def test_at_least_one_method_is_present(self) -> None:
        assert implemented_methods(self.make_policy()), (
            f"the policy implements none of {', '.join(POLICY_METHODS)}"
        )

    def test_compare_answers_in_the_agreed_shape(self) -> None:
        compare = getattr(self.make_policy(), "compare", None)
        if compare is None:
            return
        for question in self.source_questions():
            answer = compare(copy.deepcopy(question))
            if answer is None:
                continue
            relation = getattr(answer, "relation", None)
            assert relation in COMPARISON_RELATIONS, (
                f"relation {relation!r} is not one of {sorted(COMPARISON_RELATIONS)}, "
                f"for {question}"
            )
            _assert_line("the reason", getattr(answer, "reason", None), MAX_REASON_CHARS)

    def test_compare_repeats_its_answer(self) -> None:
        compare = getattr(self.make_policy(), "compare", None)
        if compare is None:
            return
        for question in self.source_questions():
            answers = [compare(copy.deepcopy(question)) for _ in range(2)]
            first, second = (
                None
                if answer is None
                else (getattr(answer, "relation", None), getattr(answer, "reason", None))
                for answer in answers
            )
            assert first == second, f"answered {first}, then {second}, to {question}"

    def test_compare_leaves_the_question_as_it_was(self) -> None:
        compare = getattr(self.make_policy(), "compare", None)
        if compare is None:
            return
        for question in self.source_questions():
            asked = copy.deepcopy(question)
            compare(asked)
            assert (asked.incoming, asked.existing) == (question.incoming, question.existing), (
                f"compare changed the sources of {question} to {asked.incoming!r} and "
                f"{asked.existing!r}"
            )

    def test_recall_notes_keep_the_limits(self) -> None:
        recall_notes = getattr(self.make_policy(), "recall_notes", None)
        if recall_notes is None:
            return
        hits = (
            RecallHit("page-1", "person", "api:crm", "2026-01-31"),
            RecallHit("page-2", "company", {"type": "user", "ref": "owner"}, None),
            RecallHit("page-3", None, None, None),
        )
        for asked in (hits, ()):
            answer = recall_notes(RecallQuestion(hits=asked, deadline=time.monotonic() + 60))
            if answer is None:
                continue
            assert isinstance(answer, Mapping), (
                f"recall_notes must return a mapping, got {type(answer).__name__}"
            )
            unknown = set(answer) - {hit.page_uid for hit in asked}
            assert not unknown, f"notes for pages that are not in the question: {unknown}"
            for uid, notes in answer.items():
                assert _is_list(notes), f"the notes for {uid} must be a sequence, got {notes!r}"
                assert len(notes) <= MAX_NOTES_PER_PAGE, (
                    f"{len(notes)} notes for {uid}, the limit is {MAX_NOTES_PER_PAGE}"
                )
                for note in notes:
                    _assert_line("a note's label", getattr(note, "label", None), MAX_LABEL_CHARS)
                    _assert_line("a note's value", getattr(note, "value", None), MAX_VALUE_CHARS)

    def test_suggested_answerers_are_candidates(self) -> None:
        suggest_answerers = getattr(self.make_policy(), "suggest_answerers", None)
        if suggest_answerers is None:
            return
        for candidates in (("person:dana", "person:lee", "person:sam"), ()):
            answer = suggest_answerers(
                AnswererQuestion(
                    item_id="item-1",
                    item_type="question",
                    store_id="store-1",
                    page_uids=("page-1",),
                    candidates=candidates,
                )
            )
            if answer is None:
                continue
            assert _is_list(answer), f"suggest_answerers must return a sequence, got {answer!r}"
            strangers = [name for name in answer if name not in candidates]
            assert not strangers, f"suggested, but not among the candidates: {strangers}"
            assert len(set(answer)) == len(answer), f"a name is repeated in {list(answer)}"
