# SPDX-License-Identifier: Apache-2.0
"""Issue athenaeum#1168 — mention-density UNION gate before a tier-3 merge call.

Every surviving ``tier1_programmatic_match`` result becomes one tier-3 merge
LLM call (``librarian.py``). Before this gate, a single incidental
word-boundary mention of ANY indexed entity was enough to trigger a full-page
merge. This suite pins the shipped UNION gate: a match survives when EITHER
it has >= ``mention_density_min_occurrences`` word-boundary occurrences in
the file, OR its key is high-specificity (>= ``mention_density_specificity_
chars`` characters, or multi-token). A match is dropped only when BOTH
conditions fail -- low-specificity key AND a singleton mention.

Per the issue's correction, this is the SHIPPED configuration (measured
-20.1% on the issue's stratified sample); the raw ">= 2 occurrences" gate
alone (measured -51.2%, never had its false-negative profile measured) is
explicitly NOT what ships.

No LLM, no network.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from athenaeum.models import EntityIndex, RawFile
from athenaeum.storage import load_entity_index
from athenaeum.tiers import (
    DEFAULT_MENTION_DENSITY_MIN_OCCURRENCES,
    DEFAULT_MENTION_DENSITY_SPECIFICITY_CHARS,
    resolve_mention_density_min_occurrences,
    resolve_mention_density_specificity_chars,
    tier1_programmatic_match,
)


def _make_raw(content: str, content_reader) -> RawFile:
    return RawFile(
        path=Path("/tmp/fake/sessions/20240407T120000Z-aabb0011.md"),
        source="sessions",
        timestamp="20240407T120000Z",
        uuid8="aabb0011",
        _content=content,
        reader=content_reader,
    )


def _index_with_names(tmp_path: Path, names: list[str], content_reader) -> EntityIndex:
    wiki = tmp_path / "wiki"
    wiki.mkdir(exist_ok=True)
    idx = load_entity_index(wiki, reader=content_reader)
    for i, name in enumerate(names):
        idx._by_name[name.lower()] = (f"uid-{i}", wiki / f"page-{i}.md")
    return idx


# ---------------------------------------------------------------------------
# The union gate itself
# ---------------------------------------------------------------------------


def test_short_single_token_key_dropped_on_single_mention(tmp_path: Path, content_reader) -> None:
    """The core gate: a short (< 8 char), single-token key mentioned ONCE
    does not survive to become a tier-3 call."""
    index = _index_with_names(tmp_path, ["orca"], content_reader=content_reader)
    raw = _make_raw("The deal closed under Subscription (Orca).", content_reader=content_reader)
    names = {n for n, _, _ in tier1_programmatic_match(raw, index)}
    assert "orca" not in names


def test_short_single_token_key_survives_on_two_mentions(tmp_path: Path, content_reader) -> None:
    """Density clause: two word-boundary occurrences clear the gate even
    though the key is short and single-token."""
    index = _index_with_names(tmp_path, ["orca"], content_reader=content_reader)
    raw = _make_raw(
        "Orca shipped the feature. Orca is the codename.", content_reader=content_reader
    )
    names = {n for n, _, _ in tier1_programmatic_match(raw, index)}
    assert "orca" in names


def test_multi_token_key_survives_on_single_mention(tmp_path: Path, content_reader) -> None:
    """Specificity clause: a multi-token key (e.g. a full personal name)
    qualifies on a single mention -- the common "named once, something
    important said" case is NOT affected by this gate."""
    index = _index_with_names(tmp_path, ["jane doe"], content_reader=content_reader)
    raw = _make_raw("Jane Doe signed the contract today.", content_reader=content_reader)
    names = {n for n, _, _ in tier1_programmatic_match(raw, index)}
    assert "jane doe" in names


def test_long_single_token_key_survives_on_single_mention(tmp_path: Path, content_reader) -> None:
    """Specificity clause: a single-token key >= 8 chars qualifies on a
    single mention (e.g. a distinctive company name)."""
    index = _index_with_names(
        tmp_path, ["athenaeum"], content_reader=content_reader
    )  # 9 chars, single token
    raw = _make_raw("We evaluated Athenaeum for the memory layer.", content_reader=content_reader)
    names = {n for n, _, _ in tier1_programmatic_match(raw, index)}
    assert "athenaeum" in names


def test_short_single_token_key_at_specificity_boundary(tmp_path: Path, content_reader) -> None:
    """Exactly 8 chars (the default specificity threshold) is exempt; 7 is not."""
    idx = _index_with_names(
        tmp_path, ["eightchr"], content_reader=content_reader
    )  # exactly 8 chars
    raw = _make_raw("Eightchr announced the merger.", content_reader=content_reader)
    names = {n for n, _, _ in tier1_programmatic_match(raw, idx)}
    assert "eightchr" in names

    idx7 = _index_with_names(
        tmp_path, ["sevench"], content_reader=content_reader
    )  # exactly 7 chars
    raw7 = _make_raw("Sevench announced the merger.", content_reader=content_reader)
    names7 = {n for n, _, _ in tier1_programmatic_match(raw7, idx7)}
    assert "sevench" not in names7


def test_junk_filter_and_density_gate_compose(tmp_path: Path, content_reader) -> None:
    """The density gate runs AFTER the athenaeum#662 junk filter -- a junk
    name stays dropped regardless of density, and a legit multi-token name
    is unaffected by either."""
    index = _index_with_names(tmp_path, ["here", "acme corp"], content_reader=content_reader)
    raw = _make_raw(
        "Here is a note. Here we go again. Acme Corp shipped.", content_reader=content_reader
    )
    names = {n for n, _, _ in tier1_programmatic_match(raw, index)}
    assert "here" not in names  # junk filter, independent of 2 occurrences
    assert "acme corp" in names


def test_no_key_stops_firing_entirely(tmp_path: Path, content_reader) -> None:
    """AC: the gate suppresses MATCHES, not KEYS -- the same short key still
    matches when density (or a later multi-token alias) qualifies it."""
    index = _index_with_names(tmp_path, ["orca"], content_reader=content_reader)
    single = _make_raw("Orca shipped the feature.", content_reader=content_reader)
    double = _make_raw(
        "Orca shipped the feature. Orca is the codename.", content_reader=content_reader
    )
    assert "orca" not in {n for n, _, _ in tier1_programmatic_match(single, index)}
    assert "orca" in {n for n, _, _ in tier1_programmatic_match(double, index)}


def test_dropped_match_is_logged_at_info_with_auditable_fields(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader
) -> None:
    """A gate drop must be auditable from production logs alone, since the
    raw file that would have carried it is unlinked after processing
    (librarian.py's post-run cleanup) -- there is no other durable record.

    INFO (not DEBUG) because INFO is the default level
    (athenaeum.logconf.configure_logging); a DEBUG-only line is invisible in
    a normal run. The line must carry the key, the file ref, the occurrence
    count, and both union-gate thresholds so a false-negative rate can be
    reconstructed later without re-running a one-off sample by hand.
    """
    index = _index_with_names(tmp_path, ["orca"], content_reader=content_reader)
    raw = _make_raw("Orca shipped the feature.", content_reader=content_reader)
    with caplog.at_level(logging.INFO, logger="athenaeum.tiers"):
        names = {n for n, _, _ in tier1_programmatic_match(raw, index)}
    assert "orca" not in names

    matches = [
        r for r in caplog.records if "mention-density match dropped" in r.message
    ]
    assert len(matches) == 1
    msg = matches[0].message
    assert "key='orca'" in msg
    assert raw.ref in msg
    assert "occurrences=1" in msg
    assert f"min_occurrences={DEFAULT_MENTION_DENSITY_MIN_OCCURRENCES}" in msg
    assert f"specificity_chars={DEFAULT_MENTION_DENSITY_SPECIFICITY_CHARS}" in msg
    assert matches[0].levelno == logging.INFO


def test_surviving_match_is_not_logged_as_dropped(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content_reader
) -> None:
    """No false alarm: a match that clears the gate emits no drop log line."""
    index = _index_with_names(tmp_path, ["jane doe"], content_reader=content_reader)
    raw = _make_raw("Jane Doe signed the contract today.", content_reader=content_reader)
    with caplog.at_level(logging.INFO, logger="athenaeum.tiers"):
        names = {n for n, _, _ in tier1_programmatic_match(raw, index)}
    assert "jane doe" in names
    assert not [
        r for r in caplog.records if "mention-density match dropped" in r.message
    ]


# ---------------------------------------------------------------------------
# Config resolvers
# ---------------------------------------------------------------------------


class TestResolveMentionDensityMinOccurrences:
    def test_default(self) -> None:
        assert resolve_mention_density_min_occurrences(None) == (
            DEFAULT_MENTION_DENSITY_MIN_OCCURRENCES
        )

    def test_operator_override(self) -> None:
        cfg = {"librarian": {"mention_density_min_occurrences": 3}}
        assert resolve_mention_density_min_occurrences(cfg) == 3

    def test_bool_rejected_as_int_subclass(self) -> None:
        cfg = {"librarian": {"mention_density_min_occurrences": True}}
        assert resolve_mention_density_min_occurrences(cfg) == (
            DEFAULT_MENTION_DENSITY_MIN_OCCURRENCES
        )

    def test_non_positive_and_malformed_fall_back(self) -> None:
        for bad in (
            None,
            {},
            {"librarian": "nope"},
            {"librarian": {"mention_density_min_occurrences": 0}},
            {"librarian": {"mention_density_min_occurrences": -1}},
            {"librarian": {"mention_density_min_occurrences": "2"}},
            {"librarian": {"mention_density_min_occurrences": 2.5}},
        ):
            assert resolve_mention_density_min_occurrences(bad) == (
                DEFAULT_MENTION_DENSITY_MIN_OCCURRENCES
            )


class TestResolveMentionDensitySpecificityChars:
    def test_default(self) -> None:
        assert resolve_mention_density_specificity_chars(None) == (
            DEFAULT_MENTION_DENSITY_SPECIFICITY_CHARS
        )

    def test_operator_override(self) -> None:
        cfg = {"librarian": {"mention_density_specificity_chars": 5}}
        assert resolve_mention_density_specificity_chars(cfg) == 5

    def test_bool_rejected_as_int_subclass(self) -> None:
        cfg = {"librarian": {"mention_density_specificity_chars": True}}
        assert resolve_mention_density_specificity_chars(cfg) == (
            DEFAULT_MENTION_DENSITY_SPECIFICITY_CHARS
        )

    def test_non_positive_and_malformed_fall_back(self) -> None:
        for bad in (
            None,
            {},
            {"librarian": "nope"},
            {"librarian": {"mention_density_specificity_chars": 0}},
            {"librarian": {"mention_density_specificity_chars": -1}},
            {"librarian": {"mention_density_specificity_chars": "8"}},
        ):
            assert resolve_mention_density_specificity_chars(bad) == (
                DEFAULT_MENTION_DENSITY_SPECIFICITY_CHARS
            )


# ---------------------------------------------------------------------------
# Operator tuning end-to-end through tier1_programmatic_match
# ---------------------------------------------------------------------------


def test_operator_can_disable_density_gate(tmp_path: Path, content_reader) -> None:
    """Setting min_occurrences=1 makes the density clause a no-op (any
    match, having occurred >= 1 time by construction, always clears it) --
    an operator escape hatch back to pre-athenaeum#1168 behavior."""
    index = _index_with_names(tmp_path, ["orca"], content_reader=content_reader)
    raw = _make_raw("Orca shipped the feature.", content_reader=content_reader)
    cfg = {"librarian": {"mention_density_min_occurrences": 1}}
    names = {n for n, _, _ in tier1_programmatic_match(raw, index, config=cfg)}
    assert "orca" in names


def test_operator_can_tighten_specificity_threshold(tmp_path: Path, content_reader) -> None:
    """Raising the specificity threshold makes a previously-exempt
    single-token key subject to the density requirement again."""
    index = _index_with_names(tmp_path, ["athenaeum"], content_reader=content_reader)  # 9 chars
    raw = _make_raw("We evaluated Athenaeum for the memory layer.", content_reader=content_reader)
    cfg = {"librarian": {"mention_density_specificity_chars": 10}}
    names = {n for n, _, _ in tier1_programmatic_match(raw, index, config=cfg)}
    assert "athenaeum" not in names  # no longer exempt, and only 1 occurrence
