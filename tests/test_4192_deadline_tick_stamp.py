# SPDX-License-Identifier: Apache-2.0
"""A triggered tick that stops at its deadline counts as a run (athenaeum#4192)."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum import batch, batch_state, librarian, stuck_ledger
from athenaeum.cli import main
from athenaeum.intake import discover_raw_files
from athenaeum.storage import content_reader_for, facade_for

_STAMP = "reasoning-trigger-stamp.json"
_CONFIG = "librarian:\n  reasoning_triggers:\n    backlog_files: 5\n"


def _root(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "knowledge"
    (root / "raw" / "sessions").mkdir(parents=True)
    (root / "wiki").mkdir()
    (root / "athenaeum.yaml").write_text(_CONFIG, encoding="utf-8")
    for n in range(3):
        (root / "raw" / "sessions" / f"2026010{n}T000000Z-aaaaaaa{n}.md").write_text(
            "a note\n", encoding="utf-8"
        )
    return root, tmp_path / "cache"


def _fake_run(root: Path, code: int, drains: int) -> Callable[..., int]:
    def _run(*args: object, **_kwargs: Any) -> int:
        for path in sorted((root / "raw" / "sessions").glob("*.md"))[:drains]:
            path.unlink()
        return code

    return _run


def _tick(
    root: Path, cache: Path, capsys: pytest.CaptureFixture[str], *extra: str
) -> tuple[int, dict[str, Any]]:
    capsys.readouterr()
    rc = main(
        ["ingest", "--if-triggered", "--path", str(root), "--cache-dir", str(cache)]
        + list(extra)
    )
    return rc, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_deadline_stop_after_work_advances_the_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cache = _root(tmp_path)
    monkeypatch.setattr(librarian, "run", _fake_run(root, 75, 1))

    rc, _payload = _tick(root, cache, capsys)

    assert rc == 75
    assert (cache / _STAMP).exists()
    # Two files remain, below backlog_files=5: nothing fires at once.
    rc, payload = _tick(root, cache, capsys)
    assert (rc, payload["trigger"]) == (0, "none")


@pytest.mark.parametrize(
    ("code", "drains"),
    [
        (75, 0),  # nothing compiled: a batch in flight, or a failed poll
        (0, 0),  # nothing compiled, although the run was clean
        (1, 1),
        (3, 1),
    ],
)
def test_no_stamp_without_a_clean_or_productive_partial_run(
    code: int,
    drains: int,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cache = _root(tmp_path)
    monkeypatch.setattr(librarian, "run", _fake_run(root, code, drains))

    rc, _payload = _tick(root, cache, capsys)

    assert rc == code
    assert not (cache / _STAMP).exists()


def test_dry_run_does_not_advance_the_stamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cache = _root(tmp_path)
    monkeypatch.setattr(librarian, "run", _fake_run(root, 75, 1))

    _tick(root, cache, capsys, "--dry-run")

    assert not (cache / _STAMP).exists()


def _hold(
    root: Path, how: str, count: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Make the first *count* waiting files ones no tick would take now."""
    config = {"librarian": {}}
    raws = sorted(
        discover_raw_files(
            facade_for(root, config),
            config,
            reader=content_reader_for(root, config),
        ),
        key=lambda r: r.ref,
    )[:count]
    if how == "leased":
        batch_state.record_handle(
            batch_state.resolve_cache_dir(),
            batch_id="b1",
            knob="classify",
            refs={f"c{n}": raw for n, raw in enumerate(raws)},
        )
        return
    if how == "refused":
        stuck_ledger.write_never_ingest_holdouts(
            facade_for(root, config),
            {r.ref: {"hash": stuck_ledger.stuck_content_hash(r)} for r in raws},
        )
        return
    if how == "orphaned":
        refs = {raw.ref for raw in raws}
        monkeypatch.setattr(batch, "orphaned_refs", lambda *a, **k: refs)
        return
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stuck_ledger.write_stuck_ledger(
        facade_for(root, config),
        {
            raw.ref: {
                "hash": stuck_ledger.stuck_content_hash(raw),
                "failures": 99 if how == "stuck" else 1,
                "last_failed": now,
            }
            for raw in raws
        },
    )


def test_exit_75_with_nothing_takeable_stamps_and_still_polls(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cache = _root(tmp_path)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "batch-cache"))
    monkeypatch.setenv("ATHENAEUM_BATCH_MODE", "1")
    _hold(root, "leased", 3, monkeypatch)
    monkeypatch.setattr(librarian, "run", _fake_run(root, 75, 0))

    rc, _payload = _tick(root, cache, capsys)

    assert rc == 75
    assert (cache / _STAMP).exists()
    # The batch holding the files still triggers the run that collects it.
    _rc, payload = _tick(root, cache, capsys)
    assert payload["trigger"] == "batch-poll"


@pytest.mark.parametrize("how", ["stuck", "backoff", "leased", "refused", "orphaned"])
@pytest.mark.parametrize(("count", "stamps"), [(3, True), (2, False)])
def test_only_a_file_a_tick_could_take_keeps_the_triggers_overdue(
    how: str,
    count: int,
    stamps: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cache = _root(tmp_path)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "batch-cache"))
    _hold(root, how, count, monkeypatch)
    monkeypatch.setattr(librarian, "run", _fake_run(root, 0, 0))

    rc, _payload = _tick(root, cache, capsys)

    assert rc == 0
    assert (cache / _STAMP).exists() is stamps


def test_files_leased_to_a_batch_are_not_backlog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root, cache = _root(tmp_path)
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "batch-cache"))
    _hold(root, "leased", 2, monkeypatch)

    capsys.readouterr()
    main(["ingest", "--evaluate-only", "--path", str(root), "--cache-dir", str(cache)])
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])

    assert payload["backlog_files"] == 1
    assert payload["backlog_bytes"] == len("a note\n")
