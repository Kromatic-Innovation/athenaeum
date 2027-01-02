# SPDX-License-Identifier: Apache-2.0
"""The figures of ``status`` read each page once, hold no run lock and stop at a limit
(athenaeum#4592)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from athenaeum import access, doctor, librarian
from athenaeum import status as status_mod
from athenaeum.cli import main
from athenaeum.request_context import acting_as
from athenaeum.storage import dir_view, facade_for
from athenaeum.storage.backends import files
from athenaeum.storage.backends.files import FilesBackend
from tests.environ_support import child_environ

PAGES = 30
CONFIG = """
storage:
  adapters:
    vault:
      backend: files
      surface_root: vault
      corpus_policy: {indexed: false, recallable: false}
  routes:
    - {page_type: confidential, to: [vault]}
"""


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setattr(librarian, "run", lambda *a, **k: 0)
    top = tmp_path / "k"
    for folder in ("wiki", "raw", "vault"):
        (top / folder).mkdir(parents=True)
    (top / "athenaeum.yaml").write_text(CONFIG, encoding="utf-8")
    for n in range(PAGES):
        child = f"related:\n- {{uid: a{n + 1:07x}, role: child}}\n" if n == 0 else ""
        gone = "merge_rejected_with: [nobody]\n" if n == 2 else ""
        (top / "wiki" / f"a{n:07x}-page.md").write_text(
            f"---\nuid: a{n:07x}\nname: Page {n}\ntype: concept\n{child}{gone}---\n\nA claim.\n",
            encoding="utf-8",
        )
    return top


def _refresh(root: Path, **options: object) -> bool:
    with acting_as(access.context.cli()), access.authorizing():
        return doctor.refresh_kept_figures(facade_for(root), dir_view(root / "wiki"), **options)


def _kept(root: Path) -> dict[str, dict[str, object]]:
    """What is kept, by figure; the corpus figures under ``""``."""
    found = {}
    for path in (root.parent / "cache").glob("status-corpus-*.json"):
        found[path.stem.removeprefix("status-corpus-")[17:]] = json.loads(path.read_text())
    found.pop("attempt", None)
    for value in found.values():
        assert isinstance(value, dict)
    return found


def _count_reads(monkeypatch: pytest.MonkeyPatch, counted: Counter[str]) -> Counter[str]:
    """How often the text of each page is read, whichever way. A listing also reads a file
    that changed a moment ago, as every page here did: not counted, so that window is shut."""
    monkeypatch.setattr(files, "RACY_WINDOW_NS", 0)
    real = FilesBackend._read_state

    def read(self: FilesBackend, target: object, **kwargs: object) -> object:
        with self._followed(target) as (_folder, name):
            if name.endswith("-page.md"):
                counted[name] += 1
        return real(self, target, **kwargs)

    monkeypatch.setattr(FilesBackend, "_read_state", read)
    return counted


def test_a_refresh_reads_each_page_once(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    counted = _count_reads(monkeypatch, Counter())
    assert _refresh(root)
    assert len(counted) == PAGES
    assert set(counted.values()) == {1}


def test_the_figures_are_what_a_scan_finds(root: Path) -> None:
    _refresh(root)
    kept = _kept(root)
    assert kept[""]["entity_count"] == PAGES
    assert kept["page_relations"]["detail"] == "1 one-sided parent/child pair(s)"
    with acting_as(access.context.cli()), access.authorizing():
        store = facade_for(root)
        for name in ("page_relations", "merge_rejected_with_targets"):
            alone = getattr(doctor, f"check_{name}")(store)
            assert kept[name]["detail"] == alone.detail.split(": ")[0]
            assert kept[name]["status"] == alone.status == "fail"


def test_a_run_measures_after_it_released_the_lock(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from athenaeum import _cmd_run

    order: list[str] = []
    real_acquire = _cmd_run._acquire_or_exit

    def acquire(*args: object, **kwargs: object) -> object:
        lock = real_acquire(*args, **kwargs)
        release = lock.release
        monkeypatch.setattr(lock, "release", lambda: (order.append("released"), release())[1])
        return lock

    monkeypatch.setattr(_cmd_run, "_acquire_or_exit", acquire)
    monkeypatch.setattr(
        doctor, "refresh_kept_figures", lambda *a, **k: order.append("measured") or True
    )
    assert main(["run", "--path", str(root)]) == 0
    assert order == ["released", "measured"]


@pytest.mark.parametrize(
    ("options", "seconds"),
    [({}, 900), ({"before_work": True}, 300), ({"deadline": 200.0}, 200)],
    ids=["no-lock-held", "under-the-lock", "deadline-of-the-run"],
)
def test_a_refresh_stops_between_two_pages_at_its_limit(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    options: dict[str, object],
    seconds: int,
) -> None:
    now = [0.0]
    monkeypatch.setattr(doctor.time, "monotonic", lambda: now[0])
    counted = _count_reads(monkeypatch, Counter())
    real = status_mod.WikiPages.in_time

    def slow(stop: float | None) -> None:
        now[0] += seconds / 10
        real(stop)

    monkeypatch.setattr(status_mod.WikiPages, "in_time", staticmethod(slow))
    with caplog.at_level("INFO"):
        assert _refresh(root, **options)
    assert 0 < len(counted) < PAGES
    assert _kept(root) == {}
    assert f"stopped after {seconds} s" in caplog.text


def test_a_refresh_that_stops_keeps_the_figures_before_it(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _refresh(root)
    before = _kept(root)
    monkeypatch.setattr(doctor, "FIGURES_LIMIT_SEC", -1)
    _refresh(root)
    assert _kept(root) == before


def test_every_run_measures_again(root: Path) -> None:
    assert main(["run", "--path", str(root)]) == 0
    assert _kept(root)[""]["entity_count"] == PAGES
    (root / "wiki" / "a0000001-page.md").unlink()
    assert main(["run", "--path", str(root)]) == 0
    assert _kept(root)[""]["entity_count"] == PAGES - 1


def _stop_in(monkeypatch: pytest.MonkeyPatch, figure: str) -> list[str]:
    """Make the time run out in *figure*; return which figures were begun, in order."""
    begun: list[str] = []
    real_check, real_corpus = doctor._page_check, status_mod.refresh_corpus_figures

    def check(name: str, *args: object) -> object:
        begun.append(name)
        if name == figure:
            raise status_mod.OutOfTime
        return real_check(name, *args)

    def corpus(*args: object) -> None:
        begun.append("corpus")
        if figure == "corpus":
            raise status_mod.OutOfTime
        real_corpus(*args)

    monkeypatch.setattr(doctor, "_page_check", check)
    monkeypatch.setattr(status_mod, "refresh_corpus_figures", corpus)
    return begun


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Seconds since a made-up evening, for the limit and for the times that are kept."""
    now = [0.0]
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(doctor.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        status_mod,
        "now_iso",
        lambda: (start + timedelta(seconds=now[0])).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )
    return now


def test_the_next_measurement_begins_with_what_was_not_reached(
    root: Path, monkeypatch: pytest.MonkeyPatch, clock: list[float]
) -> None:
    relations, rejected = "page_relations", "merge_rejected_with_targets"
    begun = _stop_in(monkeypatch, rejected)
    nights = []
    for _ in range(3):
        begun.clear()
        _refresh(root)
        nights.append(list(begun))
        clock[0] += 86400
    # Cut off as the second, it is the first of the next one; cut off as the first, the last.
    third = ["folded_page_text", "corpus", relations, rejected]
    assert nights == [[relations, rejected], [rejected], third]
    assert sorted(_kept(root)) == ["", "folded_page_text", relations]


def test_each_figure_is_measured_when_one_night_has_time_for_one(
    root: Path, monkeypatch: pytest.MonkeyPatch, clock: list[float]
) -> None:
    """The read takes 20 s and each figure 200 s, with a limit of 300 s."""
    monkeypatch.setattr(doctor, "FIGURES_LIMIT_SEC", 300)
    done: Counter[str] = Counter()
    real_read, real_check = status_mod._top_level_page_text, doctor._page_check
    real_corpus = status_mod.refresh_corpus_figures
    stops: list[float] = []

    def take(name: str) -> None:
        if clock[0] + 200 > stops[-1]:
            clock[0] = stops[-1]
            raise status_mod.OutOfTime
        clock[0] += 200
        done[name] += 1

    def read(*args: object, stop: float, **kwargs: object) -> object:
        clock[0] += 20
        stops.append(stop)
        return status_mod.WikiPages(real_read(*args, **kwargs))

    def check(name: str, *args: object) -> object:
        take(name)
        return real_check(name, *args)

    def corpus(*args: object) -> None:
        take("corpus")
        real_corpus(*args)

    monkeypatch.setattr(status_mod, "_top_level_page_text", read)
    monkeypatch.setattr(doctor, "_page_check", check)
    monkeypatch.setattr(status_mod, "refresh_corpus_figures", corpus)
    for night in range(8):
        clock[0] = night * 86400.0
        _refresh(root)
    assert sum(done.values()) == 8
    assert len(done) == 4
    assert min(done.values()) >= 2


def test_one_figure_that_always_takes_too_long_does_not_keep_out_the_others(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    begun = _stop_in(monkeypatch, "corpus")
    for _ in range(3):
        _refresh(root)
        time.sleep(1.1)  # the times are kept in seconds
    assert begun.count("page_relations") == begun.count("merge_rejected_with_targets") == 2
    assert begun.count("corpus") == 3


def test_status_says_which_figures_are_old_and_how_old(
    root: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def shown(*args: str) -> list[str]:
        capsys.readouterr()
        assert main(["status", "--path", str(root), *args]) == 0
        return [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("Not reached")]

    with monkeypatch.context() as patch:
        _stop_in(patch, "merge_rejected_with_targets")
        _refresh(root)
    (line,) = shown()
    assert "page figures (never measured)" in line
    assert "merge_rejected_with_targets of `athenaeum doctor` (never measured)" in line
    assert "page_relations" not in line
    (line,) = shown("--scan")
    assert "page figures" not in line
    _refresh(root)
    assert shown() == []


def test_an_older_measurement_does_not_replace_a_newer_one(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One that began earlier and ends later: another one ran from begin to end meanwhile."""
    real = status_mod._top_level_page_text
    nested: list[dict[str, dict[str, object]]] = []

    def read(*args: object, **kwargs: object) -> object:
        pages = real(*args, **kwargs)
        if not nested:
            nested.append({})
            (root / "wiki" / "a0000001-page.md").unlink()
            time.sleep(0.01)
            _refresh(root)
            nested[0] = _kept(root)
        return pages

    monkeypatch.setattr(status_mod, "_top_level_page_text", read)
    _refresh(root)
    assert nested[0][""]["entity_count"] == PAGES - 1
    assert _kept(root) == nested[0]


def test_figures_from_a_time_to_come_are_replaced(root: Path) -> None:
    _refresh(root)
    for path in (root.parent / "cache").glob("status-corpus-*.json"):
        value = json.loads(path.read_text())
        path.write_text(json.dumps({**value, "began": time.time() + 10**6}))
    _refresh(root)
    assert all(value["began"] <= time.time() for value in _kept(root).values())


def test_pages_may_come_and_go_while_they_are_read(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wiki = root / "wiki"
    steps: list[int] = []
    real = status_mod.WikiPages.in_time

    def change(stop: float | None) -> None:
        steps.append(1)
        if len(steps) == 2:
            (wiki / f"a{PAGES - 1:07x}-page.md").unlink()
            (wiki / "ffffffff-page.md").write_text("---\nuid: ffffffff\nname: New\n---\n\nx\n")
        real(stop)

    monkeypatch.setattr(status_mod.WikiPages, "in_time", staticmethod(change))
    _refresh(root)
    kept = _kept(root)
    assert len(kept) == 4
    assert kept[""]["entity_count"] == PAGES - 1


def test_a_wiki_that_goes_away_while_it_is_read_keeps_no_figure(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    steps: list[int] = []
    real = status_mod.WikiPages.in_time

    def change(stop: float | None) -> None:
        steps.append(1)
        if len(steps) == 3:
            for page in (root / "wiki").glob("*-page.md"):
                page.unlink()
        real(stop)

    monkeypatch.setattr(status_mod.WikiPages, "in_time", staticmethod(change))
    _refresh(root)
    assert _kept(root) == {}


KILLED = """
import os, sys
from athenaeum import librarian
from athenaeum.cli import main

librarian.run = lambda *a, **k: 0
real = os.replace

def replace(src, dst, **kwargs):
    if "status-corpus-" in str(dst) and "attempt" not in str(dst):
        os._exit(9)
    return real(src, dst, **kwargs)

os.replace = replace
main(["run", "--path", sys.argv[1]])
"""


def test_a_run_killed_while_it_keeps_a_figure_leaves_no_lock_and_no_half_file(root: Path) -> None:
    assert main(["run", "--path", str(root)]) == 0
    before = _kept(root)
    killed = subprocess.run(
        [sys.executable, "-c", KILLED, str(root)],
        env=child_environ(os.environ),
        timeout=120,
        check=False,
    )
    assert killed.returncode == 9
    assert _kept(root) == before
    assert main(["run", "--path", str(root), "--wait", "0"]) == 0
    after = _kept(root)
    assert sorted(after) == sorted(before)
    assert all(after[name]["began"] > before[name]["began"] for name in before)
