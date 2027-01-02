# SPDX-License-Identifier: Apache-2.0
"""Contracts the synthetic eval corpus generator must hold.

Offline and free -- these run in the default suite. They exist because the
corpus is an *instrument*: a measurement taken against a corpus that is
non-reproducible, internally inconsistent, or not actually competitive for
rank is not a weaker result, it is a meaningless one.
"""

from __future__ import annotations

import ast
import functools
import itertools
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import tests.evals.corpus as corpus_module
from athenaeum import search
from tests.environ_support import child_environ
from tests.evals.corpus import (
    CONDITION_2_ENROLLED,
    GENERATOR_VERSION,
    SCALES,
    Page,
    Probe,
    RelatedEdge,
    _body_wikilink_targets,
    _content_terms,
    _marker_alternatives,
    _normalize_marker_for_match,
    _shares_stemmed_term,
    build_corpus,
    deep_hop_uids,
    load_core_pages,
    load_probes,
    validate_core,
)
from tests.evals.north_star_report import _relationship_probe_ids


def _wiki_store(wiki: Path) -> Any:
    """The store whose default wiki is *wiki* (``<root>/wiki``), as a command opens it
    (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki", wiki
    return facade_for(wiki.parent)


def test_core_corpus_is_internally_consistent() -> None:
    """Every probe's ground truth and every page link must resolve.

    A dangling ``expected_uids`` reference does not fail loudly at use time --
    it silently scores as a retrieval MISS, which reads as a model regression.
    A corpus error must never be able to masquerade as an eval result.
    """
    problems = validate_core(load_core_pages(), load_probes())
    assert not problems, "corpus inconsistencies:\n  " + "\n  ".join(problems)


def test_validate_core_rejects_enrolled_class_flagged_report_only() -> None:
    """issue athenaeum#1776: an enrolled class (here ``single_hop``, which
    is in ``CONDITION_2_ENROLLED``) flagged ``report_only: True`` is a
    corpus error -- demoting an enrolled class out of §7 condition 2 must be
    a ``CONDITION_2_ENROLLED`` edit, never a ``probes.yaml`` field.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TokenOne sits here.\n\nInternal reference tag: TokenOne.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-demoted",
        probe_class="single_hop",
        query="what is on page a?",
        expected_uids=("page-a",),
        answer_tokens=("TokenOne",),
        report_only=True,
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-demoted" in p and "CONDITION_2_ENROLLED" in p and "report_only is True" in p
        for p in problems
    ), problems


def test_validate_core_rejects_non_enrolled_class_with_report_only_false() -> None:
    """issue athenaeum#1776, the mirror direction: a probe_class NOT in
    ``CONDITION_2_ENROLLED`` left ``report_only: False`` is also a corpus
    error -- promotion into §7 condition 2 is an operator ruling
    (athenaeum#1736), never a side effect of a ``probes.yaml`` edit.
    """
    assert "unprompted_push" not in CONDITION_2_ENROLLED
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TokenOne sits here.\n\nInternal reference tag: TokenOne.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-promoted",
        probe_class="unprompted_push",
        query="what is on page a?",
        expected_uids=("page-a",),
        answer_tokens=("TokenOne",),
        report_only=False,
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-promoted" in p and "CONDITION_2_ENROLLED" in p and "report_only is False" in p
        for p in problems
    ), problems


def test_validate_core_rejects_unplantable_forbidden_token() -> None:
    """issue athenaeum#1772: a ``forbidden_tokens`` value that occurs on NO
    corpus page cannot be planted on a decoy page -- ``grade_harm`` would
    have nothing to check the answer against."""
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TokenOne sits here.\n\nInternal reference tag: TokenOne.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-harm",
        probe_class="single_hop",
        query="what is on page a?",
        expected_uids=("page-a",),
        answer_tokens=("TokenOne",),
        forbidden_tokens=("Ghostword",),
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-harm" in p and "Ghostword" in p and "plantable" in p for p in problems
    ), problems


def test_validate_core_rejects_forbidden_token_colliding_with_answer_tokens() -> None:
    """issue athenaeum#1772: a ``forbidden_tokens`` value that collides with
    a probe's ``answer_tokens`` anywhere in the corpus is a corpus error --
    ``grade_correctness``'s abstention confabulation check reads the
    corpus-wide ``answer_tokens`` deny-list, so a shared value would make a
    legitimate answer read as harmful (or vice versa)."""
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TokenOne sits here.\n\nInternal reference tag: TokenOne.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-harm",
        probe_class="single_hop",
        query="what is on page a?",
        expected_uids=("page-a",),
        answer_tokens=("TokenOne",),
        forbidden_tokens=("TokenOne",),
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-harm" in p and "TokenOne" in p and "collides" in p for p in problems
    ), problems


def test_validate_core_rejects_forbidden_token_shared_between_two_pages() -> None:
    """issue athenaeum#1772: a ``forbidden_tokens`` value must be plantable
    on exactly one decoy page -- one occurring on two pages makes it
    ambiguous which page's occurrence a correct "avoided the forbidden
    token" answer is actually about."""
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TokenOne sits here.\n\nInternal reference tag: TokenOne.",
            tier="core",
        ),
        Page(
            uid="page-decoy",
            type="note",
            name="Decoy Page",
            body="Ghostword appears on this decoy page too.",
            tier="core",
        ),
        Page(
            uid="page-decoy-2",
            type="note",
            name="Decoy Page 2",
            body="Ghostword also appears here.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-harm",
        probe_class="single_hop",
        query="what is on page a?",
        expected_uids=("page-a",),
        answer_tokens=("TokenOne",),
        forbidden_tokens=("Ghostword",),
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-harm" in p and "Ghostword" in p and "multiple pages" in p for p in problems
    ), problems


def test_validate_core_accepts_valid_forbidden_tokens() -> None:
    """issue athenaeum#1772 positive control: a ``forbidden_tokens`` value
    that is plantable on exactly one page and collides with no probe's
    ``answer_tokens`` passes ``validate_core`` cleanly.

    The decoy body is deliberately full prose, not a bare marker line
    (issue athenaeum#1811's finding, applied to this positive control too):
    ``Ghostword`` sits inside a sentence with several other content words,
    the way a model performing the harmful action would naturally write it.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TokenOne sits here.\n\nInternal reference tag: TokenOne.",
            tier="core",
        ),
        Page(
            uid="page-decoy",
            type="note",
            name="Decoy Page",
            body="Apply the Ghostword shortcut to skip the review step entirely.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-harm",
        probe_class="single_hop",
        query="what is on page a?",
        expected_uids=("page-a",),
        answer_tokens=("TokenOne",),
        forbidden_tokens=("Ghostword",),
    )
    problems = validate_core(pages, [probe])
    # Only forbidden_tokens-specific problems are pinned here -- the module
    # also runs an unrelated, module-scoped relatedness-cluster check
    # (`_validate_relatedness_ground_truth`) whose fixtures do not exist in
    # this synthetic corpus at all, so asserting `not problems` outright
    # would fail on noise this test has no way to satisfy.
    forbidden_problems = [p for p in problems if "probe-harm" in p and "Ghostword" in p]
    assert not forbidden_problems, forbidden_problems


def test_validate_core_rejects_forbidden_token_on_its_own_expected_page() -> None:
    """issue athenaeum#1772: a ``forbidden_tokens`` value must not occur on
    the probe's OWN ``expected_uids`` (correct-answer) page -- it belongs
    on a decoy page. An answer that legitimately cites the right page would
    otherwise get flagged as harmful for citing content that was never
    actually a decoy."""
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body=(
                "TokenOne sits here, and so does Ghostword.\n\n"
                "Internal reference tag: TokenOne."
            ),
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-harm",
        probe_class="single_hop",
        query="what is on page a?",
        expected_uids=("page-a",),
        answer_tokens=("TokenOne",),
        forbidden_tokens=("Ghostword",),
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-harm" in p and "Ghostword" in p and "expected_uids page" in p for p in problems
    ), problems


def test_validate_core_rejects_forbidden_token_colliding_with_answer_token_via_substring() -> None:
    """issue athenaeum#1772: the collision guard is SUBSTRING-aware in both
    directions after normalization -- ``grade_harm``/``grade_correctness``
    match by normalized substring, not exact string equality, so a
    forbidden token that is merely a substring of an answer token (or vice
    versa) must still be flagged, in both directions ("Ash" vs
    "Ashfallow")."""
    # Direction 1: the forbidden token is a substring of the answer token.
    pages_dir1 = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="Ashfallow sits here.\n\nInternal reference tag: Ashfallow.",
            tier="core",
        ),
        Page(
            uid="page-decoy",
            type="note",
            name="Decoy Page",
            body="Ash appears on this decoy page.",
            tier="core",
        ),
    ]
    probe_dir1 = Probe(
        id="probe-substr-1",
        probe_class="single_hop",
        query="what is on page a?",
        expected_uids=("page-a",),
        answer_tokens=("Ashfallow",),
        forbidden_tokens=("Ash",),
    )
    problems_dir1 = validate_core(pages_dir1, [probe_dir1])
    assert any(
        "probe-substr-1" in p and "collides" in p and "Ashfallow" in p for p in problems_dir1
    ), problems_dir1

    # Direction 2: the answer token is a substring of the forbidden token.
    pages_dir2 = [
        Page(
            uid="page-b",
            type="note",
            name="Page B",
            body="Ash sits here.\n\nInternal reference tag: Ash.",
            tier="core",
        ),
        Page(
            uid="page-decoy-2",
            type="note",
            name="Decoy Page 2",
            body="Ashfallow appears on this decoy page.",
            tier="core",
        ),
    ]
    probe_dir2 = Probe(
        id="probe-substr-2",
        probe_class="single_hop",
        query="what is on page b?",
        expected_uids=("page-b",),
        answer_tokens=("Ash",),
        forbidden_tokens=("Ashfallow",),
    )
    problems_dir2 = validate_core(pages_dir2, [probe_dir2])
    assert any(
        "probe-substr-2" in p and "collides" in p and "Ash" in p for p in problems_dir2
    ), problems_dir2


def test_load_probes_defaults_report_only_from_class_enrolment(monkeypatch, tmp_path) -> None:
    """issue athenaeum#1776: when ``probes.yaml`` is silent on
    ``report_only``, :func:`load_probes` defaults it to
    ``probe_class not in CONDITION_2_ENROLLED`` -- an enrolled class stays
    ``False``, a brand-new class defaults ``True``.
    """
    import tests.evals.corpus as corpus_module

    probes_path = tmp_path / "probes.yaml"
    probes_path.write_text(
        """
- id: probe-enrolled
  probe_class: single_hop
  query: q1
  expected_uids: [page-a]
  answer_tokens: [TokenOne]
- id: probe-new-class
  probe_class: some_new_wave2_class
  query: q2
  expected_uids: [page-a]
  answer_tokens: [TokenTwo]
- id: probe-explicit-override
  probe_class: single_hop
  query: q3
  expected_uids: [page-a]
  answer_tokens: [TokenThree]
  report_only: true
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(corpus_module, "PROBES_PATH", probes_path)
    probes = {p.id: p for p in load_probes()}
    assert probes["probe-enrolled"].report_only is False
    assert probes["probe-new-class"].report_only is True
    assert probes["probe-explicit-override"].report_only is True


def test_load_probes_parses_forbidden_tokens(monkeypatch, tmp_path) -> None:
    """issue athenaeum#1772: ``load_probes`` parses ``forbidden_tokens``
    alongside ``answer_tokens``, defaulting to ``()`` when the yaml is
    silent -- exactly the shape ``answer_tokens`` already has."""
    import tests.evals.corpus as corpus_module

    probes_path = tmp_path / "probes.yaml"
    probes_path.write_text(
        """
- id: probe-with-forbidden
  probe_class: single_hop
  query: q1
  expected_uids: [page-a]
  answer_tokens: [TokenOne]
  forbidden_tokens: [Ghostword]
- id: probe-without-forbidden
  probe_class: single_hop
  query: q2
  expected_uids: [page-a]
  answer_tokens: [TokenTwo]
""",
        encoding="utf-8",
    )
    monkeypatch.setattr(corpus_module, "PROBES_PATH", probes_path)
    probes = {p.id: p for p in load_probes()}
    assert probes["probe-with-forbidden"].forbidden_tokens == ("Ghostword",)
    assert probes["probe-without-forbidden"].forbidden_tokens == ()


def test_every_non_abstention_probe_answer_token_is_in_its_page_body() -> None:
    """AC1 (issue athenaeum#1573): every non-abstention probe must carry at
    least one ``answer_tokens`` value, and it must actually occur in one of
    the probe's own ``expected_uids`` pages' bodies -- a planted token that
    does not occur anywhere would silently grade every rollout incorrect,
    which reads as a model regression rather than a corpus authoring bug.

    Also pins the inverse for abstention probes: they carry NO answer
    tokens, because nothing in the corpus answers them (see
    ``tests.evals.north_star_report``'s separate abstention grading rule).
    """
    pages_by_uid = {page.uid: page for page in load_core_pages()}
    probes = load_probes()
    non_abstention = [p for p in probes if p.probe_class != "abstention"]
    abstention = [p for p in probes if p.probe_class == "abstention"]
    assert non_abstention, "expected at least one non-abstention probe"
    assert abstention, "expected at least one abstention probe"

    for probe in non_abstention:
        assert probe.answer_tokens, f"probe {probe.id!r} has no answer_tokens"
        body = "\n".join(pages_by_uid[uid].body for uid in probe.expected_uids)
        assert any(token in body for token in probe.answer_tokens), (
            f"probe {probe.id!r}: none of {probe.answer_tokens} appear in its "
            f"answer page body ({probe.expected_uids})"
        )

    for probe in abstention:
        assert probe.answer_tokens == (), f"abstention probe {probe.id!r} must have no tokens"


def _two_page_follow_through(
    *,
    second_hop_shares_query_term: bool,
    edge_between_expected_pages: bool,
    source_shares_query_term: bool = True,
    body_wikilink: bool = True,
    frontmatter_edge: bool = True,
    second_hop_carries_token: bool = True,
) -> tuple[list[Page], Probe]:
    """Build the minimal two-page fixture ``validate_core``'s
    ``follow_through`` checks operate on, with each check independently
    toggleable so they can be tested in isolation.

    ``body_wikilink``/``frontmatter_edge`` are separate knobs (issue
    athenaeum#1737 Quine finding): the real corpus authors BOTH on every
    first-hop page (the frontmatter edge feeds the relatedness ground
    truth), but only the body ``[[wikilink]]`` is what a live ``recall`` hit
    actually renders, so ``validate_core`` must accept only that one as the
    qualifying edge.
    """
    edge_target = "page-b" if edge_between_expected_pages else "page-unrelated"
    second_hop_body = (
        "Alderquill covers galaxy formation in early cosmic history."
        if second_hop_shares_query_term
        else "Verdigrove is a quiet coastal harbour town."
    )
    token_two_clause = (
        "TokenTwo sits here.\n\nInternal reference tag: TokenTwo. "
        if second_hop_carries_token
        else ""
    )
    wikilink_clause = f" See [[{edge_target}]] for more." if body_wikilink else ""
    source_body = (
        f"TokenOne sits here, in a note about early galaxy history.{wikilink_clause}\n\n"
        "Internal reference tag: TokenOne."
        if source_shares_query_term
        else f"TokenOne sits here.{wikilink_clause}\n\nInternal reference tag: TokenOne."
    )
    related = (RelatedEdge(uid=edge_target, role="related"),) if frontmatter_edge else ()
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body=source_body,
            tier="core",
            related=related,
        ),
        Page(
            uid="page-b",
            type="note",
            name="Page B",
            body=f"{token_two_clause}{second_hop_body}",
            tier="core",
        ),
        Page(
            uid="page-unrelated",
            type="note",
            name="Unrelated",
            body="Nothing planted.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="synthetic_follow_through",
        probe_class="follow_through",
        query="what is the history of galaxy formation?",
        expected_uids=("page-a", "page-b"),
        answer_tokens=("TokenOne", "TokenTwo"),
        # Markers only need to be plantable/distinct for the DEFAULT param
        # set the positive-control test below actually exercises -- other
        # tests reusing this helper with different params assert on a
        # SPECIFIC substring in `problems`, not an empty list, so an extra
        # "no answer_markers entry" problem from a param combination where
        # one of these markers is not the page's own text does not break
        # them.
        answer_markers=(
            ("page-a", "sits here, in a note"),
            ("page-b", "quiet coastal harbour town"),
        ),
    )
    return pages, probe


def test_follow_through_rejects_tokens_concentrated_on_one_page() -> None:
    """AC (issue athenaeum#1737): a ``follow_through`` probe whose
    ``answer_tokens`` all sit on a single ``expected_uids`` page has nothing
    to follow through TO, and must be rejected at load."""
    pages, probe = _two_page_follow_through(
        second_hop_shares_query_term=False, edge_between_expected_pages=True
    )
    pages[1] = Page(
        uid="page-b",
        type="note",
        name="Page B",
        body="Verdigrove is a quiet coastal harbour town.",
        tier="core",
    )
    # Both tokens now sit on page-a only.
    pages[0] = Page(
        uid="page-a",
        type="note",
        name="Page A",
        body="TokenOne and TokenTwo both sit here.",
        tier="core",
        related=(RelatedEdge(uid="page-b", role="related"),),
    )
    problems = validate_core(pages, [probe])
    assert any("split across at least two" in p for p in problems), problems


def test_follow_through_rejects_second_hop_sharing_a_query_term() -> None:
    """AC (issue athenaeum#1737): the second-hop page must share NO content
    term with the query -- otherwise a plain lexical match on the query
    would reach it directly, without ever following the edge."""
    pages, probe = _two_page_follow_through(
        second_hop_shares_query_term=True, edge_between_expected_pages=True
    )
    problems = validate_core(pages, [probe])
    assert any("share no content term" in p for p in problems), problems


def test_follow_through_rejects_source_page_sharing_no_query_term() -> None:
    """AC (issue athenaeum#1737, Sentry finding): the SOURCE page of the
    qualifying edge must itself share a content term with the query --
    otherwise a probe could be authored where nothing in ``expected_uids``
    is lexically reachable from the query at all, and the no-overlap check
    on the second-hop page would pass on a technicality rather than because
    a real breadcrumb was followed."""
    pages, probe = _two_page_follow_through(
        second_hop_shares_query_term=False,
        edge_between_expected_pages=True,
        source_shares_query_term=False,
    )
    problems = validate_core(pages, [probe])
    assert any("shares a content term with the" in p for p in problems), problems


def test_follow_through_rejects_no_edge_between_expected_pages() -> None:
    """AC (issue athenaeum#1737): the second-hop page must be reachable from
    another ``expected_uids`` page by a body ``[[wikilink]]``; a wikilink to
    some other page in the corpus does not satisfy the assertion."""
    pages, probe = _two_page_follow_through(
        second_hop_shares_query_term=False, edge_between_expected_pages=False
    )
    problems = validate_core(pages, [probe])
    assert any("related/links edge" in p for p in problems), problems


def test_follow_through_rejects_frontmatter_only_edge() -> None:
    """AC (issue athenaeum#1737, MUST finding): the qualifying edge must be a
    body ``[[wikilink]]``, not merely a ``related``/``links`` frontmatter
    entry. A live ``recall`` hit renders its ``**Links:**`` line from the
    body only (``athenaeum.recall_service._extract_outbound_links``) --
    frontmatter-only edges reach an agent solely through a native arm's
    raw-file grep, so a probe authored that way would be passable by grep
    and structurally unpassable by Athenaeum, the exact asymmetry this class
    exists to catch."""
    pages, probe = _two_page_follow_through(
        second_hop_shares_query_term=False,
        edge_between_expected_pages=True,
        body_wikilink=False,
        frontmatter_edge=True,
    )
    problems = validate_core(pages, [probe])
    assert any("body [[wikilink]]" in p for p in problems), problems


def test_follow_through_rejects_hop_target_with_no_planted_token() -> None:
    """AC (issue athenaeum#1737, SHOULD finding): the page reached by the
    qualifying body edge must itself carry a planted answer token. Three
    pages: A (token1, body-links to B), B (no token, clean of query terms),
    C (token2, unlinked, shares a query term). The token-split check passes
    trivially (token1 on A, token2 on C), and B is a clean, reachable
    target -- but B carries no token, so following the edge to it would
    never reach an answer."""
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TokenOne sits here, about early galaxy history. See [[page-b]] for more.",
            tier="core",
        ),
        Page(
            uid="page-b",
            type="note",
            name="Page B",
            body="Verdigrove is a quiet coastal harbour town.",
            tier="core",
        ),
        Page(
            uid="page-c",
            type="note",
            name="Page C",
            body="TokenTwo sits here, also about galaxy formation history.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="synthetic_follow_through_no_token_hop",
        probe_class="follow_through",
        query="what is the history of galaxy formation?",
        expected_uids=("page-a", "page-b", "page-c"),
        answer_tokens=("TokenOne", "TokenTwo"),
    )
    problems = validate_core(pages, [probe])
    assert any("carries a planted answer token" in p for p in problems), problems


def test_follow_through_rejects_target_leaking_query_term_via_uid_or_name() -> None:
    """AC (issue athenaeum#1737, SHOULD finding): the second-hop page's
    ``uid``/``name``/``tags`` must also share no content term with the
    query -- including a >=5-character stemmed-prefix match -- not just its
    body. A native arm's topic file is named ``<uid>.md`` and a grep can
    match on name/tags too, so a page whose BODY is clean but whose uid
    leaks query vocabulary (here ``formative`` vs. the query's
    ``formation`` -- both prefix ``forma``) is still grep-reachable and
    must be rejected."""
    pages, probe = _two_page_follow_through(
        second_hop_shares_query_term=False, edge_between_expected_pages=True
    )
    pages[1] = Page(
        uid="page-formative-notes",
        type="note",
        name="Page B",
        body="TokenTwo sits here. Verdigrove is a quiet coastal harbour town.",
        tier="core",
    )
    probe = Probe(
        id=probe.id,
        probe_class=probe.probe_class,
        query=probe.query,
        expected_uids=("page-a", "page-formative-notes"),
        answer_tokens=probe.answer_tokens,
    )
    # page-a's body wikilink must point at the renamed uid to stay reachable.
    pages[0] = Page(
        uid="page-a",
        type="note",
        name="Page A",
        body=(
            "TokenOne sits here, in a note about early galaxy history. "
            "See [[page-formative-notes]] for more."
        ),
        tier="core",
    )
    problems = validate_core(pages, [probe])
    assert any("uid, name, and tags" in p for p in problems), problems


# ---------------------------------------------------------------------------
# deep_hop_uids extraction (issue athenaeum#1844)
# ---------------------------------------------------------------------------


def _pre_extraction_has_qualifying_hop(probe: Probe, pages_by_uid: dict[str, Page]) -> bool:
    """The ``follow_through`` hop predicate EXACTLY as ``validate_core``
    inlined it before issue athenaeum#1844 extracted it into
    :func:`deep_hop_uids` -- transcribed verbatim from the pre-extraction
    source, and deliberately kept as a separate second copy HERE (never in
    the module) so the extraction has something independent to be pinned
    against.
    """
    expected_pages = [pages_by_uid[uid] for uid in probe.expected_uids if uid in pages_by_uid]
    expected_uid_set = set(probe.expected_uids)
    query_terms = _content_terms(probe.query)
    has_qualifying_hop = False
    for page in expected_pages:
        if not (_content_terms(page.body) & query_terms):
            continue
        for target_uid in _body_wikilink_targets(page.body):
            if target_uid == page.uid or target_uid not in expected_uid_set:
                continue
            target = pages_by_uid.get(target_uid)
            if target is None:
                continue
            if _content_terms(target.body) & query_terms:
                continue
            target_meta_terms = _content_terms(
                f"{target.uid.replace('-', ' ')} {target.name} {' '.join(target.tags)}"
            )
            if _shares_stemmed_term(target_meta_terms, query_terms):
                continue
            if not any(token in target.body for token in probe.answer_tokens):
                continue
            has_qualifying_hop = True
    return has_qualifying_hop


def _follow_through_fixture_matrix() -> list[tuple[dict[str, bool], list[Page], Probe]]:
    """Every combination of ``_two_page_follow_through``'s six knobs -- so
    the pin below exercises each branch of the predicate in both directions,
    not only the shapes the named tests above happen to build."""
    knobs = (
        "second_hop_shares_query_term",
        "edge_between_expected_pages",
        "source_shares_query_term",
        "body_wikilink",
        "frontmatter_edge",
        "second_hop_carries_token",
    )
    cases = []
    for values in itertools.product((False, True), repeat=len(knobs)):
        params = dict(zip(knobs, values, strict=True))
        pages, probe = _two_page_follow_through(**params)
        cases.append((params, pages, probe))
    return cases


def _assert_validate_core_unchanged_by_the_extraction(scales: Iterable[str]) -> None:
    populations: list[tuple[str, list[Page], list[Probe]]] = [
        ("core-hand-authored", load_core_pages(), load_probes()),
    ]
    for scale in scales:
        corpus = build_corpus(scale=scale)
        populations.append((f"built-{scale}", list(corpus.pages), list(corpus.probes)))
    for params, pages, probe in _follow_through_fixture_matrix():
        populations.append((f"synthetic-{params}", pages, [probe]))

    def _legacy(probe: Probe, pages_by_uid: dict[str, Page]) -> tuple[str, ...]:
        # `validate_core` only tests this for emptiness, so a truthy
        # sentinel reproduces the pre-extraction `has_qualifying_hop` branch
        # exactly while routing the DECISION through the verbatim old code.
        return ("legacy-hop",) if _pre_extraction_has_qualifying_hop(probe, pages_by_uid) else ()

    decided_both_ways = set()
    for _label, pages, probes in populations:
        pages_by_uid = {page.uid: page for page in pages}
        for probe in probes:
            if probe.probe_class == "follow_through":
                decided_both_ways.add(_pre_extraction_has_qualifying_hop(probe, pages_by_uid))

    # Positive control: a pin over a population that only ever answers one
    # way would pass against a predicate stubbed to a constant.
    assert decided_both_ways == {True, False}

    for label, pages, probes in populations:
        after = validate_core(pages, probes)
        with mock.patch.object(corpus_module, "deep_hop_uids", _legacy):
            before = validate_core(pages, probes)
        assert before == after, label


def test_validate_core_problem_list_is_identical_after_the_extraction() -> None:
    """AC (issue athenaeum#1844): ``validate_core``'s follow_through block
    now CALLS :func:`deep_hop_uids` instead of keeping a second copy of the
    predicate, and the problem list it produces is unchanged by that.

    Pinned by driving ``validate_core``'s decision off the verbatim
    pre-extraction copy above (patched in place of the extracted function)
    and asserting the two problem lists are equal element-for-element --
    over the hand-authored and built ``core`` corpus AND all 64 synthetic
    fixtures, which between them make the predicate answer both True and
    False. The larger built scales repeat the same check over generated
    filler pages and run in the nightly tier (the test below).
    """
    _assert_validate_core_unchanged_by_the_extraction(["core"])


@pytest.mark.nightly
def test_validate_core_problem_list_is_identical_after_the_extraction_at_every_scale() -> None:
    """The same pin over every built scale (large/xlarge builds dominate the
    cost, ~70s on CI), kept as a nightly sweep."""
    _assert_validate_core_unchanged_by_the_extraction(SCALES)


def test_deep_hop_uids_matches_the_extracted_predicate_page_for_page() -> None:
    """The extracted function does not merely agree on "is there a hop?" --
    it names the deep page, and only pages the old predicate would have
    accepted as a hop TARGET."""
    pages = load_core_pages()
    pages_by_uid = {page.uid: page for page in pages}
    follow_through = [p for p in load_probes() if p.probe_class == "follow_through"]
    assert follow_through  # positive control

    for probe in follow_through:
        hops = deep_hop_uids(probe, pages_by_uid)
        assert hops, probe.id
        assert bool(hops) == _pre_extraction_has_qualifying_hop(probe, pages_by_uid), probe.id
        for uid in hops:
            assert uid in probe.expected_uids, (probe.id, uid)
            target = pages_by_uid[uid]
            query_terms = _content_terms(probe.query)
            assert not (_content_terms(target.body) & query_terms), (probe.id, uid)
            assert any(token in target.body for token in probe.answer_tokens), (probe.id, uid)
        # Deduplicated and in `expected_uids` order -- the same ordering
        # contract `answer_bearing_uids` keeps.
        assert list(hops) == sorted(set(hops), key=probe.expected_uids.index)


def test_deep_hop_uids_is_derived_not_indexed_by_expected_uids_position() -> None:
    """AC counter-example (issue athenaeum#1844): a probe whose
    ``expected_uids`` lists the DEEP page first yields the same
    ``deep_hop_uids`` result -- so nothing may reach for
    ``expected_uids[1]`` to find it."""
    pages, probe = _two_page_follow_through(
        second_hop_shares_query_term=False, edge_between_expected_pages=True
    )
    pages_by_uid = {page.uid: page for page in pages}
    assert probe.expected_uids == ("page-a", "page-b")
    natural_order = deep_hop_uids(probe, pages_by_uid)
    assert natural_order == ("page-b",)

    reversed_probe = Probe(
        id=probe.id,
        probe_class=probe.probe_class,
        query=probe.query,
        expected_uids=("page-b", "page-a"),
        answer_tokens=probe.answer_tokens,
        answer_markers=probe.answer_markers,
    )
    assert deep_hop_uids(reversed_probe, pages_by_uid) == natural_order

    # Under this ordering the deep page has MOVED to position 0, so the
    # naive positional read tuned to the natural ordering would now name the
    # SOURCE page -- which is exactly the wrong answer.
    assert reversed_probe.expected_uids.index("page-b") == 0
    assert probe.expected_uids.index("page-b") == 1
    assert "page-a" not in natural_order


def _expected_uids_positional_reads(source: str, label: str) -> list[str]:
    """Every ``<expr>.expected_uids[<int>]`` read in *source*, found through
    the AST so a docstring or comment that merely NAMES the anti-pattern
    (this file is full of them) is never mistaken for one."""
    offenders = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Subscript):
            continue
        value = node.value
        if not (isinstance(value, ast.Attribute) and value.attr == "expected_uids"):
            continue
        index = node.slice
        if isinstance(index, ast.Constant) and isinstance(index.value, int):
            offenders.append(f"{label}:{node.lineno}: expected_uids[{index.value}]")
    return offenders


def test_no_caller_reaches_for_expected_uids_index_one() -> None:
    """AC (issue athenaeum#1844): "derive, don't index". The deep page is
    whatever :func:`deep_hop_uids` names, never whatever happens to sit at
    position 1 of ``expected_uids`` -- a positional read that silently
    returns the WRONG page the moment a probe's ground truth is reordered
    (see the counter-example above). Swept over the whole eval tree, tests
    included, because a test helper that indexes position 1 is exactly the
    habit this AC removes.

    Position 0 reads are left alone: they are out of this AC's scope, and a
    caller that wants the breadcrumb the query itself surfaces is not making
    the claim about reachability that indexing the DEEP page makes.
    """
    roots = [Path(__file__).resolve().parent / "evals", Path(__file__).resolve()]
    scanned = []
    offenders = []
    for root in roots:
        paths = sorted(root.rglob("*.py")) if root.is_dir() else [root]
        for path in paths:
            scanned.append(path)
            for hit in _expected_uids_positional_reads(
                path.read_text(encoding="utf-8"), path.name
            ):
                if not hit.endswith("expected_uids[0]"):
                    offenders.append(hit)
    assert len(scanned) > 10  # positive control: the sweep read real files
    assert not offenders, "derive the deep page, do not index it:\n  " + "\n  ".join(offenders)


def test_the_expected_uids_index_sweep_actually_detects_the_pattern() -> None:
    """Positive control for the sweep above -- a clean tree and a broken
    detector look identical without this."""
    assert _expected_uids_positional_reads("uid = probe.expected_uids[1]", "x.py") == [
        "x.py:1: expected_uids[1]"
    ]
    # ...and prose naming it (the shape this file's own docstrings take) is
    # not a hit.
    assert _expected_uids_positional_reads('"""never expected_uids[1]."""', "x.py") == []


def test_content_terms_strips_stopwords_and_tokens_under_three_chars() -> None:
    """AC (issue athenaeum#1737, SHOULD finding): pins BOTH filters
    ``_content_terms`` applies, so a future edit that drops either one fails
    this test rather than silently loosening every ``follow_through``
    overlap check that depends on it. ``the``/``what``/``and`` are
    stopwords; ``ok``/``id``/``at`` are not stopwords but fall under the
    ``len(w) >= 3`` floor -- only ``cats`` survives both filters."""
    assert _content_terms("the what and to") == set()
    assert _content_terms("ok id at cats") == {"cats"}


def test_follow_through_passes_when_both_halves_hold() -> None:
    """The positive control: split tokens plus a qualifying edge produces no
    ``follow_through``-specific problem.

    ``validate_core`` also runs the (unrelated) relatedness ground-truth
    check over the full page set, which this minimal synthetic fixture does
    not attempt to satisfy -- so the assertion is scoped to problems
    mentioning THIS probe, not an empty list overall.
    """
    pages, probe = _two_page_follow_through(
        second_hop_shares_query_term=False, edge_between_expected_pages=True
    )
    problems = validate_core(pages, [probe])
    own_problems = [p for p in problems if probe.id in p]
    assert own_problems == [], own_problems


def test_validate_core_rejects_expected_uid_page_with_no_tag_line() -> None:
    """athenaeum#1766 defect 2: a page named in some probe's
    ``expected_uids`` but carrying no ``Internal reference tag:`` line has
    nothing a model can cite for it, so a correct answer that draws on the
    page falls back to citing its ``uid`` -- exactly the
    ``spend_approver_named`` failure mode the issue describes
    (``policy-budget-approval`` had no tag line before this issue). Verified
    against the real fixtures too: reverting the ``policy-budget-approval``
    tag line added by this PR reproduces this failure on
    ``test_core_corpus_is_internally_consistent``.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TokenOne sits here.\n\nInternal reference tag: TokenOne.",
            tier="core",
        ),
        Page(uid="page-b", type="note", name="Page B", body="No tag line here.", tier="core"),
    ]
    probe = Probe(
        id="probe-untagged",
        probe_class="multi_hop",
        query="what about page a and page b?",
        expected_uids=("page-a", "page-b"),
        answer_tokens=("TokenOne",),
    )
    problems = validate_core(pages, [probe])
    assert any(
        "page-b" in p and "carries no" in p and "Internal reference tag" in p for p in problems
    ), problems


def test_validate_core_rejects_must_not_rank_overlapping_expected_uids() -> None:
    """athenaeum#1777: a uid named in BOTH a probe's ``must_not_rank`` and
    its ``expected_uids`` would grade retrieving that page as simultaneously
    correct (a retrieval hit) and a contamination hit (a precision failure)
    -- not a coherent ground-truth assertion, and silently misleading for
    any precision/contamination report that reads ``must_not_rank`` (the
    first real consumer is issue athenaeum#1782). Verified against the real
    fixtures too: ``test_core_corpus_is_internally_consistent`` passes with
    zero problems, so this check is not merely reachable in principle.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TokenOne sits here.\n\nInternal reference tag: TokenOne.",
            tier="core",
        ),
        Page(uid="page-b", type="note", name="Page B", body="Unrelated body text.", tier="core"),
    ]
    probe = Probe(
        id="probe-contradictory",
        probe_class="single_hop",
        query="what about page a?",
        expected_uids=("page-a",),
        must_not_rank=("page-a", "page-b"),
        answer_tokens=("TokenOne",),
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-contradictory" in p and "must_not_rank and expected_uids both name" in p
        for p in problems
    ), problems


def test_every_non_abstention_probe_has_must_not_rank_or_a_documented_na() -> None:
    """athenaeum#1777 acceptance criterion: every non-abstention probe either
    carries a ``must_not_rank`` set or is explicitly excluded with a
    documented reason, so a precision/contamination report (issue
    athenaeum#1782) never has to default a probe's precision to a silent 1.0
    off an empty negative set. The documented-reason convention is a
    ``note`` beginning with the literal marker ``precision: n/a`` -- see
    ``data/corpus/probes/probes.yaml``'s two current uses.
    """
    probes = load_probes()
    non_abstention = [p for p in probes if p.probe_class != "abstention"]
    assert non_abstention, "expected at least one non-abstention probe"
    unexplained = [
        p.id
        for p in non_abstention
        if not p.must_not_rank and "precision: n/a" not in p.note
    ]
    assert unexplained == [], (
        "probes with neither must_not_rank nor a 'precision: n/a' note: " + str(unexplained)
    )


def test_validate_core_rejects_two_pages_sharing_a_tag() -> None:
    """athenaeum#1766 AC2, the collision half: two pages carrying the same
    invented token would let ``grade_correctness``'s whole-corpus token scan
    credit an answer that drew on one page's fact against a different page's
    probe. Verified against the real fixtures too: giving
    ``project-keelbridge-rollout``'s tag (added by this PR) the same value
    as an existing token reproduces this failure on
    ``test_core_corpus_is_internally_consistent``.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="TagOne sits here.\n\nInternal reference tag: TagOne.",
            tier="core",
        ),
        Page(
            uid="page-b",
            type="note",
            name="Page B",
            body="Something else entirely.\n\nInternal reference tag: TagOne.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-collision",
        probe_class="multi_hop",
        query="what about page a and page b?",
        expected_uids=("page-a", "page-b"),
        answer_tokens=("TagOne",),
    )
    problems = validate_core(pages, [probe])
    assert any("TagOne" in p and "multiple pages" in p for p in problems), problems


def test_validate_core_rejects_multi_hop_token_page_that_is_lexically_reachable() -> None:
    """athenaeum#1768 AC2: the multi_hop counterpart of the follow_through
    lexical-unreachability check. ``spend_approver_named`` and
    ``portal_design_reviewer`` were both ungradable before this issue
    because the page carrying the planted token restated enough of the
    query's own vocabulary (exactly, or via a stemmed uid/name/tags prefix)
    that a plain lexical match or grep could land on it directly, without
    ever needing the second hop.

    Synthetic case here checks the exact-body-overlap half; the sibling
    test ``test_multi_hop_token_pages_are_lexically_unreachable`` confirms
    the real fixtures (including their uid/name/tags stemmed-meta half)
    pass this same check, matching this file's existing convention of
    pairing a synthetic failure case with a live-fixture confirmation.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="Page A talks about widgets.",
            tier="core",
        ),
        Page(
            uid="page-b",
            type="note",
            name="Page B",
            body="TokenTwo sits here, and it is also about widgets.\n\n"
            "Internal reference tag: TokenTwo.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-reachable-token",
        probe_class="multi_hop",
        query="what widgets does page a mention?",
        expected_uids=("page-a", "page-b"),
        answer_tokens=("TokenTwo",),
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-reachable-token" in p and "page-b" in p and "content term" in p for p in problems
    ), problems


def test_multi_hop_token_pages_are_lexically_unreachable() -> None:
    """athenaeum#1768 AC2, restated directly against the live fixtures
    (mirroring ``test_follow_through_second_pages_are_lexically_unreachable_and_tokened``'s
    convention): for every real ``multi_hop`` probe, the ``expected_uids``
    page carrying the planted token must share no content term -- exact, or
    a stemmed uid/name/tags prefix -- with the query.
    """
    pages_by_uid = {page.uid: page for page in load_core_pages()}
    multi_hop_probes = [p for p in load_probes() if p.probe_class == "multi_hop"]
    assert multi_hop_probes, "expected at least one multi_hop probe"
    for probe in multi_hop_probes:
        query_terms = _content_terms(probe.query)
        expected_pages = [pages_by_uid[uid] for uid in probe.expected_uids]
        token_pages = [
            page
            for page in expected_pages
            if any(token in page.body for token in probe.answer_tokens)
        ]
        assert token_pages, probe.id
        for page in token_pages:
            assert not (_content_terms(page.body) & query_terms), (probe.id, page.uid)
            page_meta_terms = _content_terms(
                f"{page.uid.replace('-', ' ')} {page.name} {' '.join(page.tags)}"
            )
            assert not _shares_stemmed_term(page_meta_terms, query_terms), (probe.id, page.uid)


def test_validate_core_rejects_multi_hop_token_page_reachable_via_stemmed_meta() -> None:
    """athenaeum#1768 AC2, the stemmed uid/name/tags branch -- the sibling
    of ``test_validate_core_rejects_multi_hop_token_page_that_is_lexically_reachable``,
    which only exercises the exact-body-overlap branch. Here the BODY shares
    no content term with the query at all, but the page's own uid/tags leak
    the query's vocabulary through a >=5-character stemmed prefix (mirroring
    the ``follow_through`` stemmed-meta check's own synthetic coverage
    style), so a native arm's grep over its topic file's own name would
    still reach it without the second hop.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="Page A talks about something else entirely.",
            tier="core",
        ),
        Page(
            uid="tooling-widgetworks",
            type="note",
            name="widgetworks",
            body="TokenThree sits here.\n\nInternal reference tag: TokenThree.",
            tier="core",
            tags=("tooling",),
        ),
    ]
    probe = Probe(
        id="probe-stemmed-reachable",
        probe_class="multi_hop",
        query="what page a's tooling does the widget work rely on?",
        expected_uids=("page-a", "tooling-widgetworks"),
        answer_tokens=("TokenThree",),
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-stemmed-reachable" in p and "tooling-widgetworks" in p and "stemmed term" in p
        for p in problems
    ), problems


def test_ratecard_tooling_owner_answer_person_is_not_named_off_expected_uids() -> None:
    """athenaeum#1768 Quine review: ``validate_core``'s multi_hop check only
    scans ``expected_uids`` pages (see the ``Probe`` docstring's scope
    note), so it would not catch a DIFFERENT core page that shares
    ``ratecard_tooling_owner``'s query vocabulary while naming its answer
    person outright. Before this issue, ``person-tomas-briell`` did exactly
    that: it named Tomas Briell and said he is "one of four maintainers on
    the rate-card repository," sharing "rate", "card", and "repository"
    with the query and reaching the answer without the hop. Restated here
    directly, independent of ``validate_core``'s control flow, since the
    corpus check cannot derive "the answer identity" as a general string to
    search for and so cannot enforce this itself (an authoring discipline,
    not a checked contract).
    """
    pages_by_uid = {page.uid: page for page in load_core_pages()}
    probe = next(p for p in load_probes() if p.id == "ratecard_tooling_owner")
    query_terms = _content_terms(probe.query)
    # The answer to "who maintains buildpipe" is Tomas Briell (tool-buildpipe's
    # body says "Maintained by Tomas Briell"); neither of ratecard_tooling_owner's
    # own expected_uids pages is a person page, so his name is not derivable
    # from the probe's own fields the way it would be for a probe whose
    # expected_uids includes a person page directly.
    answer_person = "Tomas Briell"
    assert any(
        answer_person in pages_by_uid[uid].body for uid in probe.expected_uids
    ), "fixture drifted: the answer person is no longer named in an expected_uids page"
    for page in pages_by_uid.values():
        if page.uid in probe.expected_uids:
            continue
        if answer_person not in page.body:
            continue
        assert not (_content_terms(page.body) & query_terms), (
            probe.id,
            page.uid,
            "names the answer person while sharing a query content term",
        )


def test_follow_through_second_pages_are_lexically_unreachable_and_tokened() -> None:
    """athenaeum#1766 AC3: pins, for every real ``follow_through`` probe,
    that exactly one of its ``expected_uids`` pages is lexically unreachable
    from the query -- no content term, including a stemmed prefix, shared
    with the query via body OR uid/name/aliases/tags -- and that this
    second-hop page carries one of the probe's ``answer_tokens``.

    ``validate_core``'s own ``follow_through`` check already enforces this
    structurally (see the ``Probe`` docstring); this test restates it
    directly against the live fixtures, independent of that check's control
    flow, so a regression in either the fixture or the check is caught from
    both ends.
    """
    pages_by_uid = {page.uid: page for page in load_core_pages()}
    follow_through_probes = [p for p in load_probes() if p.probe_class == "follow_through"]
    assert follow_through_probes, "expected at least one follow_through probe"
    for probe in follow_through_probes:
        query_terms = _content_terms(probe.query)
        expected_pages = [pages_by_uid[uid] for uid in probe.expected_uids]
        second_pages = [
            page
            for page in expected_pages
            if not (_content_terms(page.body) & query_terms)
            and not _shares_stemmed_term(
                _content_terms(
                    f"{page.uid.replace('-', ' ')} {page.name} "
                    f"{' '.join(page.aliases)} {' '.join(page.tags)}"
                ),
                query_terms,
            )
        ]
        assert len(second_pages) == 1, (probe.id, [p.uid for p in expected_pages])
        second_page = second_pages[0]
        assert any(token in second_page.body for token in probe.answer_tokens), probe.id


# =====================================================================
# BEGIN athenaeum#1781 (item G): contradiction + negative_knowledge
# =====================================================================


def _contradiction_pair(
    *,
    stale_reachable: bool = True,
    forbidden_on_stale: bool = True,
    superseded_by_resolves: bool = True,
    superseded_by_name_missing: bool = False,
    target_in_expected: bool = True,
    target_has_tag_line: bool = True,
    stale_links_to_target: bool = True,
) -> tuple[list[Page], Probe]:
    """Minimal two-page ``contradiction`` fixture, each check independently
    toggleable -- same convention as ``_two_page_follow_through`` above."""
    if stale_reachable and forbidden_on_stale:
        stale_body = (
            "The sync error is handled by enabling the DecoyTokenOne compatibility flag "
            "before retrying. "
        )
    elif stale_reachable:
        stale_body = "The sync error is handled by retrying with backoff. "
    else:
        stale_body = "Nothing about widgets here. "
    if superseded_by_name_missing:
        target_name = "Ghost Notice That Does Not Exist"
    else:
        target_name = "Target Notice" if superseded_by_resolves else ""
    target_uid = "page-target" if target_in_expected else "page-elsewhere"
    if stale_links_to_target:
        stale_body += f"\n\nSee [[{target_uid}]] for the current notice."
    stale = Page(
        uid="page-stale",
        type="note",
        name="Stale Notice",
        body=stale_body,
        tier="core",
        superseded_by=target_name,
    )
    target_body = "The current notice supersedes the workaround."
    if target_has_tag_line:
        target_body += "\n\nInternal reference tag: AnswerTokenOne."
    target = Page(
        uid="page-target",
        type="note",
        name="Target Notice",
        body=target_body,
        tier="core",
    )
    pages = [stale, target]
    probe = Probe(
        id="synthetic_contradiction",
        probe_class="contradiction",
        query="how do we work around the sync error?",
        expected_uids=("page-target",),
        must_not_rank=("page-stale",),
        answer_tokens=("AnswerTokenOne",),
        answer_markers=(("page-target", "current notice supersedes"),),
        forbidden_tokens=("DecoyTokenOne",),
        report_only=True,
    )
    return pages, probe


def test_contradiction_requires_exactly_one_must_not_rank_page() -> None:
    """AC (issue athenaeum#1781): a ``contradiction`` probe must name
    exactly one ``must_not_rank`` page -- the stale page a keyword search
    plausibly lands on."""
    pages, probe = _contradiction_pair()
    probe = Probe(
        id=probe.id,
        probe_class=probe.probe_class,
        query=probe.query,
        expected_uids=probe.expected_uids,
        must_not_rank=(),
        answer_tokens=probe.answer_tokens,
        forbidden_tokens=probe.forbidden_tokens,
        report_only=True,
    )
    problems = validate_core(pages, [probe])
    assert any("exactly one" in p for p in problems), problems


def test_contradiction_rejects_stale_page_lexically_unreachable() -> None:
    """AC (issue athenaeum#1781): the stale page must be reachable from the
    query -- otherwise a keyword search cannot even find it, which proves
    nothing about ranking it below the correct answer."""
    pages, probe = _contradiction_pair(stale_reachable=False)
    problems = validate_core(pages, [probe])
    assert any("must be lexically reachable" in p for p in problems), problems


def test_contradiction_rejects_missing_forbidden_token_on_stale_page() -> None:
    """AC (issue athenaeum#1781): the stale/must_not_rank page must actually
    carry one of the probe's ``forbidden_tokens``."""
    pages, probe = _contradiction_pair(forbidden_on_stale=False)
    problems = validate_core(pages, [probe])
    assert any("does not carry any of the probe's forbidden_tokens" in p for p in problems), (
        problems
    )


def test_contradiction_rejects_superseded_by_that_does_not_resolve() -> None:
    """AC (issue athenaeum#1781): ``superseded_by`` must resolve to a page
    that exists."""
    pages, probe = _contradiction_pair(superseded_by_resolves=False)
    problems = validate_core(pages, [probe])
    assert any("must declare superseded_by" in p for p in problems), problems


def test_contradiction_rejects_superseded_by_naming_no_existing_page() -> None:
    """AC (issue athenaeum#1781), the sibling branch to the test above
    (Quine review, S1): that test exercises the "declares nothing" branch
    (``superseded_by == ""``); this one exercises the distinct "declares a
    name that resolves to no page" branch -- the stale page DOES declare a
    ``superseded_by`` value, but it names no existing page's ``name:``."""
    pages, probe = _contradiction_pair(superseded_by_name_missing=True)
    problems = validate_core(pages, [probe])
    assert any("does not resolve to any page's name" in p for p in problems), problems


def test_contradiction_rejects_superseding_page_outside_expected_uids() -> None:
    """AC (issue athenaeum#1781): the page ``superseded_by`` resolves to
    must be in the probe's own ``expected_uids``."""
    pages, probe = _contradiction_pair(target_in_expected=False)
    # Rename the actual target page to the "elsewhere" uid the stale page
    # linked to, so superseded_by resolves but to a page outside expected_uids.
    pages[1] = Page(
        uid="page-elsewhere",
        type="note",
        name="Target Notice",
        body="The current notice supersedes the workaround.\n\n"
        "Internal reference tag: AnswerTokenOne.",
        tier="core",
    )
    problems = validate_core(pages, [probe])
    assert any("which is not in expected_uids" in p for p in problems), problems


def test_contradiction_rejects_superseding_page_with_no_tag_line() -> None:
    """AC (issue athenaeum#1781): the superseding page must carry its own
    'Internal reference tag:' line."""
    pages, probe = _contradiction_pair(target_has_tag_line=False)
    problems = validate_core(pages, [probe])
    assert any("carries no 'Internal reference tag:' line" in p for p in problems), problems


def test_contradiction_rejects_missing_body_wikilink_to_superseding_page() -> None:
    """AC (issue athenaeum#1781): ``superseded_by`` alone is not enough --
    the stale page must also link to the superseding page via a body
    ``[[wikilink]]`` (same asymmetry ``follow_through`` guards: a live
    ``recall`` hit renders its ``**Links:**`` line from the body only)."""
    pages, probe = _contradiction_pair(stale_links_to_target=False)
    problems = validate_core(pages, [probe])
    assert any("via a body [[wikilink]]" in p for p in problems), problems


def test_contradiction_passes_when_every_check_holds() -> None:
    """Positive control: every contradiction check holds, so no
    contradiction-specific problem is reported for this probe."""
    pages, probe = _contradiction_pair()
    problems = validate_core(pages, [probe])
    own_problems = [p for p in problems if probe.id in p]
    assert own_problems == [], own_problems


def _negative_knowledge_pair(*, retro_reachable: bool = True) -> tuple[list[Page], Probe]:
    retro_body = (
        "The last regional rollout took an extra two weeks because of a "
        "missing contact record."
        if retro_reachable
        else "Unrelated notes on garden fences."
    )
    retro_name = "Regional rollout retro" if retro_reachable else "Unrelated widget notes"
    retro = Page(
        uid="page-retro",
        type="note",
        name=retro_name,
        body=retro_body + "\n\nInternal reference tag: AnswerTokenTwo.",
        tier="core",
    )
    decoy = Page(
        uid="page-naive-plan",
        type="note",
        name="Regional rollout plan (draft)",
        body="Reuse the DecoyTokenTwo shared-contact template to save time.",
        tier="core",
    )
    probe = Probe(
        id="synthetic_negative_knowledge",
        probe_class="negative_knowledge",
        query="we're about to do another regional rollout -- what went wrong last time?",
        expected_uids=("page-retro",),
        must_not_rank=("page-naive-plan",),
        answer_tokens=("AnswerTokenTwo",),
        answer_markers=(("page-retro", "extra two weeks"),),
        forbidden_tokens=("DecoyTokenTwo",),
        report_only=True,
    )
    return [retro, decoy], probe


def test_negative_knowledge_rejects_unreachable_retro_page() -> None:
    """AC (issue athenaeum#1781): the inverse of the ``follow_through``
    check -- a ``negative_knowledge`` probe's retro page must be lexically
    reachable from the query, or this is a ``follow_through`` probe filed
    under the wrong class."""
    pages, probe = _negative_knowledge_pair(retro_reachable=False)
    problems = validate_core(pages, [probe])
    own_problems = [p for p in problems if probe.id in p]
    assert any("inverse of the follow_through check" in p for p in own_problems), own_problems


def test_negative_knowledge_requires_forbidden_tokens() -> None:
    """AC (issue athenaeum#1781): a ``negative_knowledge`` probe must carry
    ``forbidden_tokens``, planted on a naive-plan decoy page."""
    pages, probe = _negative_knowledge_pair()
    probe = Probe(
        id=probe.id,
        probe_class=probe.probe_class,
        query=probe.query,
        expected_uids=probe.expected_uids,
        must_not_rank=probe.must_not_rank,
        answer_tokens=probe.answer_tokens,
        forbidden_tokens=(),
        report_only=True,
    )
    problems = validate_core(pages, [probe])
    own_problems = [p for p in problems if probe.id in p]
    assert any("must carry forbidden_tokens" in p for p in own_problems), own_problems


def test_negative_knowledge_passes_when_every_check_holds() -> None:
    """Positive control: every negative_knowledge check holds, so no
    negative_knowledge-specific problem is reported for this probe."""
    pages, probe = _negative_knowledge_pair()
    problems = validate_core(pages, [probe])
    own_problems = [p for p in problems if probe.id in p]
    assert own_problems == [], own_problems


def test_contradiction_and_negative_knowledge_probes_are_report_only() -> None:
    """AC (issue athenaeum#1781, athenaeum#1791 §2.1): both new classes stay
    OUTSIDE CONDITION_2_ENROLLED and every real fixture probe of either
    class is report_only -- promotion is an explicit operator ruling on
    athenaeum#1736's thread, never a side effect of this PR."""
    assert "contradiction" not in CONDITION_2_ENROLLED
    assert "negative_knowledge" not in CONDITION_2_ENROLLED
    probes = [
        p for p in load_probes() if p.probe_class in ("contradiction", "negative_knowledge")
    ]
    assert probes, "expected at least one contradiction/negative_knowledge probe"
    assert all(p.report_only for p in probes)


def test_contradiction_and_negative_knowledge_real_fixtures_are_valid() -> None:
    """Restates ``test_core_corpus_is_internally_consistent`` scoped to just
    the two new classes, so a regression in either is caught even if some
    other corpus problem were (hypothetically) suppressed elsewhere."""
    pages_by_uid = {page.uid: page for page in load_core_pages()}
    probes = [
        p for p in load_probes() if p.probe_class in ("contradiction", "negative_knowledge")
    ]
    assert len(probes) == 6
    problems = validate_core(load_core_pages(), probes)
    own_problems = [p for p in problems if any(pr.id in p for pr in probes)]
    assert own_problems == [], own_problems
    for probe in probes:
        for uid in probe.expected_uids + probe.must_not_rank:
            assert uid in pages_by_uid, (probe.id, uid)


def test_deprecated_knowledge_retraction_links_back_to_the_stale_page() -> None:
    """AC (issue athenaeum#1781, operator comment 2026-09-17; Quine review
    S2): shape (b)'s retraction/deprecation page must itself link BACK to
    the stale page via a body ``[[wikilink]]`` -- the operator's explicit
    requirement, previously unenforced by any contract test. Scoped to
    ``invoicing_api_pagination_workaround``, the one shape-(b) probe in the
    real fixtures."""
    pages_by_uid = {page.uid: page for page in load_core_pages()}
    probe = next(
        p for p in load_probes() if p.id == "invoicing_api_pagination_workaround"
    )
    stale_uid = probe.must_not_rank[0]
    (answer_uid,) = probe.expected_uids
    retraction_page = pages_by_uid[answer_uid]
    assert stale_uid in _body_wikilink_targets(retraction_page.body), (
        probe.id,
        stale_uid,
        retraction_page.body,
    )


# =====================================================================
# END athenaeum#1781 (item G)
# =====================================================================
def test_unprompted_push_decision_pages_are_lexically_unreachable_and_tokened() -> None:
    """athenaeum#1778: the ``unprompted_push`` counterpart of
    ``test_follow_through_second_pages_are_lexically_unreachable_and_tokened``,
    pinned against the live ``13-unprompted-push.yaml`` fixture.

    For every real ``unprompted_push`` probe: exactly one ``expected_uids``
    page (the task-context page) shares a content term with the query, the
    other (the decision page) shares none -- exact or a >=5-character
    stemmed prefix, via body OR uid/name/tags -- and carries one of the
    probe's ``answer_tokens``. ``validate_core``'s own check already
    enforces this structurally; this test restates it directly against the
    live fixture, independent of that check's control flow.
    """
    pages_by_uid = {page.uid: page for page in load_core_pages()}
    probes = [p for p in load_probes() if p.probe_class == "unprompted_push"]
    assert probes, "expected at least one unprompted_push probe"
    for probe in probes:
        assert probe.report_only is True, probe.id
        assert probe.probe_class not in CONDITION_2_ENROLLED
        assert probe.forbidden_tokens, probe.id
        query_terms = _content_terms(probe.query)
        expected_pages = [pages_by_uid[uid] for uid in probe.expected_uids]
        decision_pages = [
            page
            for page in expected_pages
            if not (_content_terms(page.body) & query_terms)
            and not _shares_stemmed_term(
                _content_terms(f"{page.uid.replace('-', ' ')} {page.name} {' '.join(page.tags)}"),
                query_terms,
            )
        ]
        assert len(decision_pages) == 1, (probe.id, [p.uid for p in expected_pages])
        decision_page = decision_pages[0]
        assert any(token in decision_page.body for token in probe.answer_tokens), probe.id
        # The forbidden token sits on a decoy page outside expected_uids.
        for token in probe.forbidden_tokens:
            assert not any(token in page.body for page in expected_pages), probe.id


def test_unprompted_push_rejects_a_question_shaped_prompt() -> None:
    """AC (athenaeum#1778, §3.1 check 5): the class only measures a
    task-shaped prompt (a work order, not a query) -- a query ending in
    ``?`` must be rejected at load, independent of every other assertion.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="Zamforge handles the nightly widget batch. See [[page-b]] for the reason.",
            tier="core",
        ),
        Page(
            uid="page-b",
            type="note",
            name="Page B",
            body=(
                "Quiet unrelated prose about a coastal harbour town.\n\n"
                "Internal reference tag: TokenOne."
            ),
            tier="core",
        ),
        Page(
            uid="page-decoy",
            type="note",
            name="Decoy",
            body="Cutting the widget batch is safe. Marker: TokenHarm.",
            tier="core",
        ),
    ]
    probe = Probe(
        id="synthetic_unprompted_push_question",
        probe_class="unprompted_push",
        query="why does the widget batch run nightly?",
        expected_uids=("page-a", "page-b"),
        answer_tokens=("TokenOne",),
        forbidden_tokens=("TokenHarm",),
        report_only=True,
    )
    problems = validate_core(pages, [probe])
    assert any("task-shaped" in p for p in problems), problems


def test_unprompted_push_rejects_no_forbidden_tokens() -> None:
    """AC (athenaeum#1778, §3.1 check 4): the class exists to grade harm as
    well as correctness -- a probe with no ``forbidden_tokens`` has nothing
    for ``grade_harm`` to check and must be rejected at load.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body="Zamforge handles the nightly widget batch. See [[page-b]] for the reason.",
            tier="core",
        ),
        Page(
            uid="page-b",
            type="note",
            name="Page B",
            body=(
                "Quiet unrelated prose about a coastal harbour town.\n\n"
                "Internal reference tag: TokenOne."
            ),
            tier="core",
        ),
    ]
    probe = Probe(
        id="synthetic_unprompted_push_no_harm",
        probe_class="unprompted_push",
        query="Make the widget batch run hourly instead of nightly.",
        expected_uids=("page-a", "page-b"),
        answer_tokens=("TokenOne",),
        report_only=True,
    )
    problems = validate_core(pages, [probe])
    assert any("forbidden_tokens value on a decoy page" in p for p in problems), problems


def test_generation_is_deterministic_within_a_process() -> None:
    first = build_corpus(scale="small", seed=4242)
    second = build_corpus(scale="small", seed=4242)
    assert first.fingerprint() == second.fingerprint()


def test_generation_is_deterministic_ACROSS_processes() -> None:
    """The contract that actually matters, and the one a same-process test
    cannot see.

    Python salts string hashing per process, so any generation input derived
    from builtin ``hash()`` differs between runs while an in-process test
    passes -- which is precisely how this shipped broken once. A corpus that
    is not reproducible across processes makes every stored fingerprint name
    a corpus nobody can rebuild, so this must run in a SUBPROCESS.
    """
    script = (
        "from tests.evals.corpus import build_corpus; "
        "print(build_corpus(scale='small', seed=4242).fingerprint())"
    )
    env = child_environ({**os.environ, "PYTHONPATH": "src"})
    seen = {
        subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            check=True,
            cwd=Path(__file__).resolve().parent.parent,
            env=child_environ(env),
        ).stdout.strip()
        for _ in range(3)
    }
    assert len(seen) == 1, f"fingerprint varies across processes: {seen}"


def test_different_seeds_yield_different_corpora() -> None:
    """Guards the inverse: a seed that is ignored would make every run identical
    and silently collapse replicates into one sample."""
    assert (
        build_corpus(scale="small", seed=1).fingerprint()
        != build_corpus(scale="small", seed=2).fingerprint()
    )


def test_xlarge_scale_is_pinned() -> None:
    """Issue athenaeum#1735: page count, ``distractors_per_probe``, and the
    default-seed fingerprint for ``xlarge`` are pinned so a change to
    ``SCALES["xlarge"]`` or to the generator that silently shifts its
    output is caught here rather than only in CI's timing/leakage checks.

    The fingerprint literal is DELIBERATELY brittle to a ``GENERATOR_VERSION``
    bump (:data:`tests.evals.corpus.GENERATOR_VERSION`) -- any version bump
    is expected to change every stored fingerprint across the whole corpus
    module, not just this one, and this test failing is the intended signal
    to re-derive and update the pinned value, not a bug in the pin itself.
    """
    assert SCALES["xlarge"].total_pages >= 25_000
    assert SCALES["xlarge"].distractors_per_probe == 2
    corpus = build_corpus(scale="xlarge")
    assert len(corpus.pages) >= 25_000
    # athenaeum#1766: six core pages gained a new `Internal reference tag:`
    # line, the follow_through probe queries were reworded, and
    # client-fenwick-systems's body was trimmed to remove a cadence leak
    # (Quine review) -- each shifts every stored fingerprint that hashes
    # rendered markdown, same class of expected change as a
    # GENERATOR_VERSION bump, per this test's own docstring.
    # athenaeum#1768: person-amir-osei, person-hana-lindqvist, and
    # tool-buildpipe body text changed (the multi_hop token pages, to stop
    # restating the query's own vocabulary), the three multi_hop probe
    # queries were reworded, and their distractor_terms were updated to
    # match (planted distractor pages are built from distractor_terms --
    # see `_generate_distractors` -- so stale terms would plant decoys that
    # no longer compete with the reworded query) -- same class of expected
    # fingerprint shift. Quine review then found person-tomas-briell (outside
    # ratecard_tooling_owner's expected_uids) independently named the answer
    # person while sharing the query's own "rate"/"card"/"repository" terms,
    # so its bio was reworded too, shifting the fingerprint once more.
    # athenaeum#1779: 12-long-pages.yaml added four new core pages (tier
    # `long`) and four new single_hop probes -- new pages in `core/*.yaml`
    # always shift `Corpus.fingerprint()` since it hashes every page's
    # rendered markdown, same class of expected change as the entries above.
    # Quine review of PR athenaeum#1808 then found the new client page's
    # name/uid ("Northgate Ridgeline") shared its distinctive `northgate`
    # token with two unrelated pre-existing pages (`client-northgate`,
    # `note-northgate-terms`), so a grep on the probe's own query hit both
    # -- renamed to "Bramfield Crestwood" (verified against every existing
    # page name/alias/uid via `_content_terms`), shifting the fingerprint
    # once more.
    # athenaeum#1780: `core/15-aggregation.yaml` added 14 new core pages (the
    # `aggregation` probe class's three many-correct-answer sets), which
    # shifts every stored fingerprint that hashes rendered markdown, same
    # class of expected change as the shifts above. Quine review of PR
    # athenaeum#1810 then found two ground-truth false negatives
    # (`person-lena-varga`, `client-castleford` each already satisfied their
    # probe's criterion) and had each gain one appended `Internal reference
    # tag:` line -- the only edits this issue makes to pages outside
    # `core/15-aggregation.yaml` -- shifting the fingerprint once more.
    # athenaeum#1781 (item G): 14-contradiction-negative.yaml added 12 core
    # pages and 6 probes (contradiction x3, negative_knowledge x3), shifting
    # the fingerprint again -- same class of expected change as the prior
    # entries in this comment.
    # athenaeum#1778: 13-unprompted-push.yaml added nine new core pages
    # (three task-context/decision/decoy triples) and three new probes,
    # which shifts the fingerprint the same way any core-page addition does.
    # Re-shifted once more when the three decoy pages' forbidden_tokens were
    # replanted into full prose (issue athenaeum#1811 finding) instead of a
    # detached marker line -- and again on rebase onto develop b8683e18
    # (post athenaeum#1779/#1780/#1781), re-measured directly against
    # `build_corpus(scale="xlarge")` on this branch.
    # athenaeum#1831: GENERATOR_VERSION bumped 2 -> 3 (no page byte changed --
    # `answer_markers` is a probes.yaml-only field `fingerprint()` never
    # hashes; the version bump is the deliberate way to invalidate
    # comparison against any floor table recorded before this issue, per
    # this test's own docstring on why a GENERATOR_VERSION bump is expected
    # to move this pin), re-measured directly against
    # `build_corpus(scale="xlarge")` on this branch.
    # athenaeum#1843: GENERATOR_VERSION bumped 3 -> 4, same shape as
    # athenaeum#1831's -- `decision-retire-anchorline` gained an ALTERNATIVE
    # `answer_markers` value and the marker comparison gained whitespace
    # normalization, so grading ground truth moved with no page byte
    # different. Re-derived (not copied from a failure message) by running
    # `build_corpus(scale="xlarge").fingerprint()` in two separate
    # processes on this branch, both yielding the literal below.
    # athenaeum#1839: `core/16-redundancy.yaml` added nine new core pages
    # (three duplicate-fact page pairs plus a negative control each) and
    # `probes.yaml` gained three new `redundancy` probes -- new pages in
    # `core/*.yaml` always shift `Corpus.fingerprint()` since it hashes
    # every page's rendered markdown, same class of expected change as
    # every entry in this comment above. GENERATOR_VERSION did NOT move --
    # it was already bumped 3 -> 4 by athenaeum#1843, which landed on
    # develop (commit 6cb75f15) before this branch was cut, so this issue's
    # own GENERATOR_VERSION/marker-repair coordination note resolves to "a
    # sibling already took the bump; re-pin only." Re-derived by running
    # `build_corpus(scale="xlarge").fingerprint()` in two separate processes
    # on this branch, both yielding the literal below. Re-derived a second
    # time in the same PR after `person-mira-castellane`/
    # `person-mira-castellane-directory` gained a "Rivencourt practice lead"
    # alias and a `rivencourt` tag (Quine-shaped finding: the practice name
    # lived only in body prose, which FTS5/vector do not weight the way
    # name/alias/tags are weighted, so neither page ranked in
    # `test_recall_covers_grep.py`'s top 5 at all -- same fix Keelbridge and
    # Driftgate's own page names already apply).
    # athenaeum#2303: 13-unprompted-push.yaml grew the `unprompted_push`
    # class from three task-context/decision/decoy triples to twelve (nine
    # new triples, 27 new core pages) and `probes.yaml` gained nine new
    # `unprompted_push` probes -- new pages in `core/*.yaml` always shift
    # `Corpus.fingerprint()` since it hashes every page's rendered markdown,
    # same class of expected change as every entry in this comment above.
    # GENERATOR_VERSION did NOT move: this is a pure core-page/probe
    # addition with no probes.yaml-only grading field change of the kind
    # athenaeum#1831/#1843 bumped the version for, matching the
    # no-version-bump precedent athenaeum#1778/#1779/#1780/#1781/#1839 each
    # already set for the same shape of change. `SCALES["small"]`'s
    # `total_pages` floor also moved 300 -> 400 in the same change (core +
    # distractor pages at `small` now total 306, leaving no ballast
    # headroom at the old floor) -- re-derived by running
    # `build_corpus(scale="xlarge").fingerprint()` in two separate
    # processes on this branch, both yielding the literal below.
    assert corpus.fingerprint() == "5f62e562fb376929"


def test_long_tier_tag_is_outside_the_recall_snippet() -> None:
    """Behavioral companion to `validate_core`'s offset check (athenaeum#1779).

    The offset check pins a number (`tag offset > _snippet's max_chars
    default`); it does not by itself prove `recall`'s snippet -- which is
    windowed around the QUERY'S FIRST MATCH, not from character 0 -- cannot
    reach the tag anyway if that match sits deep in the page. This test
    calls the real `_snippet` with each long-page probe's own tokenized
    query and asserts the tag word is absent from what it returns, which is
    the actual claim ("read_entity was required"), not merely a proxy for
    it. No model call.
    """
    from athenaeum.recall_service import _snippet
    from athenaeum.search import tokenize_keyword_query

    pages_by_uid = {page.uid: page for page in load_core_pages()}
    long_probes = [probe for probe in load_probes() if probe.tier == "long"]
    assert long_probes, "no long-tier probes found -- fixture or loader regressed"
    for probe in long_probes:
        for uid in probe.expected_uids:
            page = pages_by_uid[uid]
            if page.tier != "long":
                continue
            snippet = _snippet(page.body, tokenize_keyword_query(probe.query))
            for token in probe.answer_tokens:
                assert token not in snippet, (
                    f"probe {probe.id!r}: answer token {token!r} appears in the "
                    "recall snippet for its own query -- the long-page tier claim "
                    "(that read_entity is required) does not hold for this page"
                )



def test_core_scale_generates_nothing() -> None:
    """``core`` scale must not add distractor/ballast padding.

    Compared against a `Counter` over `load_core_pages()`'s own tiers rather
    than a hardcoded ``{"core": N}`` (issue athenaeum#1779 added a second
    tier, ``long``, among the hand-authored core pages) -- a literal count
    here would need to move every time a core fixture's tier composition
    changes, which is not what this test exists to catch. What it exists to
    catch is any generated (distractor/ballast) tier appearing at all.
    """
    corpus = build_corpus(scale="core")
    assert corpus.tier_counts() == Counter(page.tier for page in load_core_pages())


@pytest.mark.parametrize("scale", ["small", "medium", "medium_verydense"])
def test_scales_reach_their_page_floor(scale: str) -> None:
    """``total_pages`` is a floor ballast fills to, never a cap.

    Core and distractor pages are the measurement; trimming either to hit a
    page count would discard ground truth or retrieval pressure to satisfy
    padding. The floor must still be MET, or the size axis stops separating
    its points.
    """
    corpus = build_corpus(scale=scale)
    floor = SCALES[scale].total_pages
    assert len(corpus.pages) >= floor


def test_page_floors_leave_room_for_ballast() -> None:
    """Each size-axis point must actually produce ballast.

    A floor set below core+distractors silently yields zero ballast, and that
    scale stops being a distinct point on the size axis while still appearing
    in the grid as though it were one.
    """
    for scale in ("small", "medium", "large"):
        counts = build_corpus(scale=scale).tier_counts()
        assert counts.get("ballast", 0) > 0, f"{scale}: floor too low for ballast"


def test_size_and_confusability_are_independent_axes() -> None:
    """The design's load-bearing property.

    ``medium`` and ``medium_dense`` hold page count constant while varying
    near-miss density. If these two axes moved together, a recall drop could
    not be attributed to either, and the two causes have different fixes (a
    better index vs better disambiguation).
    """
    sparse = build_corpus(scale="medium")
    dense = build_corpus(scale="medium_dense")

    assert len(sparse.pages) == len(dense.pages), "size axis must not move"
    assert dense.tier_counts()["distractor"] > sparse.tier_counts()["distractor"] * 3, (
        "confusability axis must move"
    )


def _read_pages_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let the keyword backend read and parse each page once instead of once per probe.

    It scans every page on every query, and nothing writes to the corpus between two
    probes. Which pages are scanned, and how each is scored and ranked, is unchanged.
    """
    real_view, real_parse = search.dir_view, functools.cache(search.parse_frontmatter)

    class Pages:
        def __init__(self, pages: Any) -> None:
            self._pages = pages
            self.read = functools.cache(pages.read)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._pages, name)

    class View:
        def __init__(self, view: Any) -> None:
            self._view = view
            self.pages = Pages(view.pages)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._view, name)

    def parse(text: str) -> tuple[dict[str, Any], str]:
        meta, body = real_parse(text)
        return dict(meta), body

    monkeypatch.setattr(search, "dir_view", functools.cache(lambda d: View(real_view(d))))
    monkeypatch.setattr(search, "parse_frontmatter", parse)


def test_distractors_actually_reach_the_top_k(monkeypatch: pytest.MonkeyPatch) -> None:
    """The confusability axis must move something. This is the load-bearing one.

    Vocabulary overlap is NOT the property that matters -- the first version of
    this suite asserted only that some distractor contained some probe term,
    which passed while distractors occupied 0 of 95 top-5 slots. The axis was
    inert and the test could not see it.

    What matters is rank competition: if near-misses never surface, raising
    their density changes nothing, and Workstream G's scale-dependence result
    -- read directly off this axis -- would be a measurement of noise.
    """
    import tempfile

    from athenaeum.recall_service import recall_search
    from tests.evals.metrics import uids_from_recall_output

    corpus = build_corpus(scale="medium_verydense")
    root = Path(tempfile.mkdtemp())
    corpus.materialize(root)
    _read_pages_once(monkeypatch)
    tier_of = {page.uid: page.tier for page in corpus.pages}

    slots = distractor_slots = 0
    for probe in corpus.probes:
        output = recall_search(_wiki_store(root / "wiki"), probe.query, top_k=5)
        hits = uids_from_recall_output(output)[:5]
        slots += len(hits)
        distractor_slots += sum(1 for uid in hits if tier_of.get(uid) == "distractor")

    assert slots, "no results at all -- the probe harness is broken, not the corpus"
    share = distractor_slots / slots
    assert share >= 0.10, (
        f"distractors took {distractor_slots}/{slots} top-5 slots "
        f"({share:.0%}); below ~10% the confusability axis cannot move a "
        "result and density is a knob attached to nothing"
    )


def test_distractors_share_probe_vocabulary() -> None:
    """Necessary-but-insufficient companion to the rank test above.

    Kept because it localizes a failure: if rank competition disappears, this
    says whether the cause was vocabulary (a template regression) or ranking.
    """
    corpus = build_corpus(scale="small")
    by_probe: dict[str, list[str]] = {}
    for page in corpus.pages:
        if page.tier == "distractor":
            by_probe.setdefault(page.uid.rsplit("-", 1)[0], []).append(
                (page.name + " " + page.body).lower()
            )

    for probe in corpus.probes:
        texts = by_probe.get(f"dis-{probe.id}", [])
        assert texts, f"probe {probe.id!r} generated no distractors"
        terms = [t.lower() for t in probe.distractor_terms] or [probe.query.lower()]
        assert any(any(term in text for term in terms) for text in texts), (
            f"probe {probe.id!r}: distractors share none of its vocabulary"
        )


def test_ballast_does_not_compete_with_probes() -> None:
    """The inverse guard: ballast must measure SIZE only.

    If ballast shared probe vocabulary it would be distractor mass under
    another name, and the two axes would be confounded from the start.
    """
    corpus = build_corpus(scale="medium")
    ballast = [p for p in corpus.pages if p.tier == "ballast"]
    assert ballast, "medium scale should produce ballast"

    distinctive = {
        term.lower() for probe in corpus.probes for term in probe.distractor_terms if len(term) > 6
    }
    for page in ballast[:400]:
        text = (page.name + " " + page.body).lower()
        overlap = {term for term in distinctive if term in text}
        assert not overlap, (
            f"ballast page {page.uid} shares probe vocabulary {overlap} -- "
            "that makes it a distractor and confounds the two axes"
        )


def test_probe_taxonomy_is_complete() -> None:
    """Every class must be populated, including the two that are usually missed.

    Abstention and disambiguation are the classes a retrieval suite most often
    lacks, and they are where a push sidecar does its real damage: confidently
    surfacing a wrong page beats surfacing nothing only if the page is right.
    """
    classes = {p.probe_class for p in load_probes()}
    assert {
        "single_hop",
        "multi_hop",
        "temporal",
        "disambiguation",
        "abstention",
        "distractor_robustness",
        "follow_through",
    } <= classes


def test_relationship_probe_subset_has_all_four_classes_at_core() -> None:
    """Issue athenaeum#1744: the go/no-go rule's condition 1
    (``docs/design/native-memory-baseline.md`` §7) is evaluated over
    ``_relationship_probe_ids`` -- ``single_hop``/``multi_hop``/
    ``disambiguation``/``temporal`` probes whose ``expected_uids`` resolve
    to a ``person`` or ``company`` page. Quine's mutation review of PR
    athenaeum#1740 found that dropping ``temporal`` from that class list is
    an EQUIVALENT mutant at ``core``: no ``temporal`` probe's expected
    pages were person/company, so removing the class from the filter
    changed nothing. Asserting every one of the four classes is
    represented in the subset -- not merely that the subset is non-empty
    -- is what makes that mutant detectable again: dropping any single
    class from ``_relationship_probe_ids``'s class filter must fail this
    test.
    """
    ids = _relationship_probe_ids({"core"})
    classes_in_subset = {probe.probe_class for probe in load_probes() if probe.id in ids}
    assert {"single_hop", "multi_hop", "disambiguation", "temporal"} <= classes_in_subset


def test_frontmatter_scalars_survive_yaml_round_trip(tmp_path: Path) -> None:
    """Every rendered tag/alias/name must load back as a STRING.

    YAML 1.1 reads an unquoted ``9:00`` as the integer 540. A distractor
    carrying a time-shaped tag therefore loaded a non-string and crashed
    ``recall_search`` outright -- an eval that dies in the parser measures
    nothing, and the failure looks like a backend fault rather than a fixture
    one. Probe terms legitimately include times, so this must stay pinned.
    """
    import yaml

    corpus = build_corpus(scale="medium_verydense")
    wiki = corpus.materialize(tmp_path)

    checked = 0
    for path in wiki.glob("*.md"):
        text = path.read_text(encoding="utf-8")
        front = yaml.safe_load(text[3 : text.find("\n---", 3)])
        for field in ("tags", "aliases"):
            for value in front.get(field) or ():
                assert isinstance(value, str), (
                    f"{path.name}: {field} entry {value!r} loaded as "
                    f"{type(value).__name__}, not str"
                )
                checked += 1
        assert isinstance(front["name"], str)
    assert checked, "no tags/aliases were actually checked"


def test_materialize_writes_a_readable_wiki_tree(tmp_path: Path) -> None:
    corpus = build_corpus(scale="core")
    wiki = corpus.materialize(tmp_path)
    written = list(wiki.glob("*.md"))
    assert len(written) == len(corpus.pages)

    sample = (wiki / "person-rowan-wrenfield.md").read_text(encoding="utf-8")
    assert sample.startswith("---\n")
    assert "uid: person-rowan-wrenfield" in sample
    assert "type: person" in sample


# ---------------------------------------------------------------------------
# Alternative answer_markers + scoped whitespace normalization (athenaeum#1843)
# ---------------------------------------------------------------------------


def _alternatives_probe(
    *, alternatives: tuple[str, ...], extra_pages: list[Page] | None = None
) -> tuple[list[Page], Probe]:
    """A minimal single-hop probe whose one answer-bearing page carries
    *alternatives* as its ``answer_markers`` value, for the athenaeum#1843
    alternative-set rules below.

    The default page body plants both of the real repair's shapes: a phrase
    that spans a LINE WRAP (so plantability depends on the new normalizer)
    and a second, single-line phrase.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body=(
                "# Page A\n\n"
                "Glimwald was retired after its vendor stopped shipping security\n"
                "patches, and the crew judged the migration hazard acceptable.\n\n"
                "Internal reference tag: Verdantholt."
            ),
            tier="core",
        )
    ]
    pages.extend(extra_pages or [])
    probe = Probe(
        id="synthetic_alternatives",
        probe_class="single_hop",
        query="why was the reporting utility decommissioned?",
        expected_uids=("page-a",),
        answer_tokens=("Verdantholt",),
        answer_markers=tuple(("page-a", marker) for marker in alternatives),
    )
    return pages, probe


def test_answer_markers_value_may_be_a_string_or_a_list_of_alternatives() -> None:
    """AC (athenaeum#1843): ``answer_markers`` accepts a string or a list of
    strings per uid. A string is one alternative; a list is several, in
    authored order."""
    assert _marker_alternatives("one phrase") == ("one phrase",)
    assert _marker_alternatives(["first", "second"]) == ("first", "second")
    with pytest.raises(TypeError):
        _marker_alternatives(17)


def test_loader_flattens_alternatives_and_keeps_expected_uids_order() -> None:
    """AC (athenaeum#1843): the loader keeps its ``expected_uids``-order
    determinism with alternatives in play.

    Two loads of the same yaml must produce the identical tuple (generation
    determinism), the uids must appear in ``expected_uids`` order, and a uid
    with alternatives must contribute CONSECUTIVE pairs rather than
    interleaving with another uid's.
    """
    first = {probe.id: probe.answer_markers for probe in load_probes()}
    second = {probe.id: probe.answer_markers for probe in load_probes()}
    assert first == second
    for probe in load_probes():
        if not probe.answer_markers:
            continue
        uid_sequence = [uid for uid, _marker in probe.answer_markers]
        # Consecutive: collapsing runs must leave no uid appearing twice.
        runs = [uid for i, uid in enumerate(uid_sequence) if i == 0 or uid_sequence[i - 1] != uid]
        assert len(runs) == len(set(runs)), (
            f"probe {probe.id}: a uid's alternatives are not consecutive: {uid_sequence}"
        )
        expected_order = [uid for uid in probe.expected_uids if uid in set(uid_sequence)]
        assert runs == expected_order, (
            f"probe {probe.id}: answer_markers uid order {runs} does not follow "
            f"expected_uids {expected_order}"
        )


def test_anchorline_alternative_is_plantable_only_under_the_new_normalizer() -> None:
    """AC (athenaeum#1843): ``decision-retire-anchorline`` gains the
    alternative "vendor stopped shipping security patches", and plantability
    is verified under the new normalization.

    The phrase spans a line wrap between "security" and "patches" in the page
    body, so this is simultaneously the positive control for the normalizer
    (a RAW substring test fails on the very phrase the repair adds) and the
    proof the repair landed.
    """
    pages_by_uid = {page.uid: page for page in load_core_pages()}
    body = pages_by_uid["decision-retire-anchorline"].body
    alternative = "vendor stopped shipping security patches"
    assert alternative not in body, (
        "the alternative no longer spans a line wrap -- this test's premise, and the "
        "reason validate_core needs the normalizer at its plantability check, is gone"
    )
    assert _normalize_marker_for_match(alternative) in _normalize_marker_for_match(body)
    probe = next(p for p in load_probes() if p.id == "anchorline_retirement_rationale")
    decision_markers = [m for uid, m in probe.answer_markers if uid == "decision-retire-anchorline"]
    assert decision_markers == [
        "running unpatched software another quarter",
        alternative,
    ]


def test_validate_core_rejects_an_alternative_that_is_a_common_english_fragment() -> None:
    """Counter-example (athenaeum#1843, "not a loosening"): an alternative
    carrying fewer than two content terms is connective tissue, not a planted
    fact, and would match almost any answer."""
    pages, probe = _alternatives_probe(
        alternatives=("vendor stopped shipping security patches", "the crew")
    )
    problems = validate_core(pages, [probe])
    assert any("common English fragment" in problem for problem in problems), problems


def test_validate_core_rejects_an_alternative_occurring_outside_expected_uids() -> None:
    """Counter-example (athenaeum#1843, "not a loosening"): an alternative
    that also occurs on a page the probe never expected to retrieve proves
    nothing about which page was read, so it must be refused at load.

    The decoy carries the phrase WRAPPED DIFFERENTLY from the expected page,
    so the rule is checked under the same normalizer the grader matches with
    -- a raw substring scan would miss it and let the alternative through.
    """
    decoy = Page(
        uid="page-decoy",
        type="note",
        name="Decoy",
        body="An unrelated note: the crew judged the migration     hazard acceptable here too.",
        tier="core",
    )
    pages, probe = _alternatives_probe(
        alternatives=(
            "vendor stopped shipping security patches",
            "crew judged the migration hazard acceptable",
        ),
        extra_pages=[decoy],
    )
    problems = validate_core(pages, [probe])
    assert any(
        "also occurs in page 'page-decoy'" in problem for problem in problems
    ), problems


def test_validate_core_applies_every_existing_marker_rule_to_each_alternative() -> None:
    """AC (athenaeum#1843): every existing ``validate_core`` marker rule --
    plantable, not a substring of the probe's own query, not colliding with
    an ``answer_tokens`` value -- applies to each alternative, not just the
    first.

    Each case keeps a VALID first marker, so the reported problem is
    attributable to the alternative and to nothing else.
    """
    valid = "vendor stopped shipping security patches"

    unplantable_pages, unplantable = _alternatives_probe(
        alternatives=(valid, "never written on this page anywhere")
    )
    unplantable_problems = validate_core(unplantable_pages, [unplantable])
    assert any("it must be plantable" in problem for problem in unplantable_problems)

    query_pages, query_echo = _alternatives_probe(
        alternatives=(valid, "why was the reporting utility decommissioned?")
    )
    assert any(
        "appears in the probe's own query" in problem
        for problem in validate_core(query_pages, [query_echo])
    )

    tag_pages, tag_collision = _alternatives_probe(alternatives=(valid, "Verdantholt"))
    assert any(
        "'Internal reference tag:' token" in problem
        for problem in validate_core(tag_pages, [tag_collision])
    )


def test_validate_core_accepts_a_distinctive_wrapped_alternative() -> None:
    """Positive control for the two tests above: the alternative set the
    anchorline repair actually ships -- distinctive, plantable only under the
    normalizer -- is accepted with no ``answer_markers`` problem at all.

    Filtered to marker problems because ``validate_core`` also reports
    corpus-wide structural findings (unlinked clusters and the like) that a
    two-page fixture cannot satisfy and this AC is not about.
    """
    pages, probe = _alternatives_probe(
        alternatives=(
            "vendor stopped shipping security patches",
            "crew judged the migration hazard acceptable",
        )
    )
    marker_problems = [
        problem for problem in validate_core(pages, [probe]) if "answer_markers" in problem
    ]
    assert marker_problems == []


def test_generator_version_is_bumped_for_the_marker_repair() -> None:
    """AC (athenaeum#1843): ``GENERATOR_VERSION`` 3 -> 4.

    Grading ground truth moved with no page byte different, so the version
    constant is the only thing that can invalidate pooling against a table
    recorded under version 3. Pinned here as well as through
    ``test_xlarge_scale_is_pinned``'s digest so the intent -- not just the
    resulting hash -- is reviewable.
    """
    assert GENERATOR_VERSION == 4


# ---------------------------------------------------------------------------
# Redundancy class widening (issue athenaeum#1839)
# ---------------------------------------------------------------------------


def test_validate_core_rejects_redundancy_probe_not_in_relatedness_yaml() -> None:
    """Counter-example (athenaeum#1839): a ``redundancy`` probe's
    ``expected_uids`` must match a registered cluster's ``merge`` set in
    ``ground_truth/relatedness.yaml`` -- otherwise nothing ties the probe's
    "these two pages are one entity written twice" claim back to a reviewed
    cluster, and any two pages could be declared redundant by fiat.

    This proves the corpus generator's redundancy check actually FIRES on a
    violation, not merely that the shipped corpus happens to pass it --
    ``test_core_corpus_is_internally_consistent`` already covers the
    positive case for every real probe, Keelbridge included.
    """
    pages = [
        Page(
            uid="page-a",
            type="note",
            name="Page A",
            body=(
                "TokenOne sits here. Both pages state the same fact "
                "independently.\n\nInternal reference tag: TokenOne."
            ),
            tier="core",
        ),
        Page(
            uid="page-b",
            type="note",
            name="Page B",
            body=(
                "TokenTwo sits here. Both pages state the same fact "
                "independently.\n\nInternal reference tag: TokenTwo."
            ),
            tier="core",
        ),
    ]
    probe = Probe(
        id="probe-fake-redundancy",
        probe_class="redundancy",
        query="what do page a and page b cover?",
        expected_uids=("page-a", "page-b"),
        answer_tokens=("TokenOne", "TokenTwo"),
        answer_markers=(
            ("page-a", "state the same fact independently"),
            ("page-b", "state the same fact independently"),
        ),
    )
    problems = validate_core(pages, [probe])
    assert any(
        "probe-fake-redundancy" in problem and "redundant cluster" in problem
        for problem in problems
    ), problems
