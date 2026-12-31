# SPDX-License-Identifier: Apache-2.0
"""Counts by day are right at any hour, in any time zone.

Ledgers stamp instants in UTC. West of UTC in the evening, and east of it in the
morning, the UTC date is not the local one.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from typing import Any

import pytest

from athenaeum import decision_budget, metrics, page_recompile_queue
from athenaeum.clock import now_iso

#: Zone -> a local time at which the UTC date is another day.
WALL = {
    "America/New_York": "2026-06-10T21:00:00-04:00",
    "Pacific/Auckland": "2026-06-10T09:00:00+12:00",
}


@pytest.fixture(params=sorted(WALL))
def now(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[datetime]:
    """The clock and the zone of one of :data:`WALL`."""
    if not hasattr(time, "tzset"):
        pytest.skip("the zone cannot be set here")
    monkeypatch.setenv("TZ", request.param)
    time.tzset()
    instant = datetime.fromisoformat(WALL[request.param]).astimezone(timezone.utc)

    class Day(date):
        @classmethod
        def today(cls) -> date:
            return date.fromtimestamp(instant.timestamp())

    monkeypatch.setattr(page_recompile_queue, "date", Day)
    monkeypatch.setattr(metrics, "date", Day)
    assert instant.date() != Day.today()
    yield instant
    monkeypatch.undo()
    time.tzset()


def _ledger(monkeypatch: pytest.MonkeyPatch, *stamps: datetime | str) -> None:
    rows = [
        {"kind": "apply", "ts": stamp if isinstance(stamp, str) else now_iso(stamp)}
        for stamp in stamps
    ]
    monkeypatch.setattr(page_recompile_queue, "_ledger_target", lambda *_a: None)
    monkeypatch.setattr(page_recompile_queue, "_ledger_present", lambda _t: True)
    monkeypatch.setattr(
        page_recompile_queue, "read_page_recompile_ledger", lambda *_a, **_k: rows
    )


@pytest.mark.parametrize("days", [0, 1, 4])
def test_nights_since_progress(now: datetime, monkeypatch: pytest.MonkeyPatch, days: int) -> None:
    _ledger(monkeypatch, now - timedelta(days=days))

    assert page_recompile_queue.nights_since_progress(None) == days  # type: ignore[arg-type]


def test_applied_in_the_last_seven_days(now: datetime, monkeypatch: pytest.MonkeyPatch) -> None:
    _ledger(monkeypatch, now, now - timedelta(days=6), now - timedelta(days=7))

    assert page_recompile_queue.applied_last_7_days(None) == 2  # type: ignore[arg-type]


def test_the_age_of_an_item(now: datetime) -> None:
    local = now.astimezone().date()

    assert metrics.days_since(now_iso(now)) == 0
    assert metrics.days_since(local.isoformat()) == 0
    assert metrics.days_since(now_iso(now - timedelta(days=3))) == 3


def test_the_queue_figures(now: datetime) -> None:
    item: dict[str, Any] = {"created_at": now_iso(now)}
    event = {"raised_at": now_iso(now), "answered_at": now_iso(now)}

    depth = decision_budget.queue_depth_trend([item], [event], window_days=2, now=now)

    assert decision_budget.item_age_p95_days([item], now=now) == 0
    assert decision_budget.items_per_day([event], window_days=1, now=now) == 1
    assert [row["depth"] for row in depth] == [0, 1]


def _zone(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    monkeypatch.setenv("TZ", name)
    time.tzset()


def test_written_in_auckland_read_in_new_york(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same moment: what Auckland dated "today" is tomorrow in New York."""
    now = datetime(2026, 6, 9, 21, 0, tzinfo=timezone.utc)
    _zone(monkeypatch, "Pacific/Auckland")
    dated = now.astimezone().date().isoformat()  # 2026-06-10
    stamp = now.astimezone().isoformat()
    _zone(monkeypatch, "America/New_York")
    today = now.astimezone().date()  # 2026-06-09
    assert today.isoformat() < dated
    for written in (dated, stamp, now_iso(now)):
        assert metrics.days_since(written, today=today) == 0
        item = {"created_at": written}
        assert decision_budget.item_age_p95_days([item], now=now) == 0
        assert decision_budget.queue_depth_trend([item], [], window_days=1, now=now)[0][
            "depth"
        ] == 1
        _ledger(monkeypatch, written)
        assert page_recompile_queue.nights_since_progress(None, now=today) == 0
        assert page_recompile_queue.applied_last_7_days(None, now=today) == 1


@pytest.mark.parametrize("zone", ["Etc/GMT+12", "UTC", "Etc/GMT-14"])
def test_the_budget_age_does_not_depend_on_the_time_zone(
    monkeypatch: pytest.MonkeyPatch, zone: str
) -> None:
    """A breach of this figure withholds auto-apply: it counts elapsed time."""
    _zone(monkeypatch, zone)
    now = datetime(2026, 6, 20, 1, 0, tzinfo=timezone.utc)
    items = [{"created_at": "2026-06-10T02:00:00Z"}]
    assert decision_budget.item_age_p95_days(items, now=now) == 9
    items = [{"created_at": "2026-06-10"}]
    assert decision_budget.item_age_p95_days(items, now=now) == 10
