# SPDX-License-Identifier: Apache-2.0
"""The shared timestamp parsers in ``athenaeum.clock`` (athenaeum#3385)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from athenaeum.clock import now_iso, parse_ts, parse_ts_utc


@pytest.mark.parametrize("raw", [None, 5, "", "not a date", b"2026-01-01"])
def test_unparseable_input_is_none(raw: object) -> None:
    assert parse_ts(raw) is None
    assert parse_ts_utc(raw) is None


def test_z_suffix_parses_aware_utc() -> None:
    expected = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
    assert parse_ts("2026-01-02T03:04:05Z") == expected
    assert parse_ts_utc("2026-01-02T03:04:05Z") == expected


def test_parse_ts_keeps_naive_but_parse_ts_utc_assumes_utc() -> None:
    assert parse_ts("2026-01-02T03:04:05").tzinfo is None  # type: ignore[union-attr]
    assert parse_ts_utc("2026-01-02T03:04:05") == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def test_parse_ts_utc_converts_an_offset_to_utc() -> None:
    parsed = parse_ts_utc("2026-01-02T03:04:05+02:00")
    assert parsed is not None and parsed.utcoffset() == timedelta(0)
    assert parsed == datetime(2026, 1, 2, 1, 4, 5, tzinfo=timezone.utc)


def test_now_iso_round_trips_through_parse_ts() -> None:
    stamp = now_iso(datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc))
    assert stamp == "2026-01-02T03:04:05Z"
    assert parse_ts(stamp) == datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
