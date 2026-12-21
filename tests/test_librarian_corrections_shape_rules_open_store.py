# SPDX-License-Identifier: Apache-2.0
"""athenaeum#3862: the librarian corrections and shape-rule phase writers are bound.

One test per entry point of group G15 (``_run_correction_phase`` and
``_run_shape_rule_phase``). Each drives the REAL phase inside ``record_unbound_writes``,
asserts the phase did its work and that none of the group's rows (the write sites the
unbound-view inventory names) took the unbound branch. ``test_negative_control_*`` hide
every owning store from the views and show the recorder then sees the same runs write
unbound, so the assertions can fail.

A row is a ``(module, function)`` write site, not a whole module: ``rules.py`` also holds
other groups' writers, which this group does not own.
"""

from __future__ import annotations

import dataclasses
import gc
import json
import subprocess
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import rules as rules_mod
from athenaeum.compiled_exempt import COMPILED_EXEMPT_FILENAME
from athenaeum.corrections import load_parked_corrections
from athenaeum.librarian import RunContext, _run_correction_phase, _run_shape_rule_phase
from athenaeum.models import TokenUsage
from athenaeum.rules import append_shape_rule_disposition_row
from athenaeum.storage import facade as facade_mod
from athenaeum.storage import resolve_store_arg, wiki_dir
from tests.reader_support import facade_over
from tests.unbound_writes import UnboundWrites, record_unbound_writes, refusal_off


def _rs(path, kind):
    """The store a path stood for as the old *kind* parameter (athenaeum#3919)."""
    from athenaeum import storage

    return storage.resolve_store_arg(path, kind).store

#: The write sites of the group's rows: ``(module under src/athenaeum, function)``.
_ROWS = frozenset(
    {
        ("compiled_exempt.py", "mark_exempt"),
        ("corrections.py", "_append_jsonl_line"),
        ("corrections.py", "_retire_batch"),
        ("corrections.py", "_update_parked_corrections"),
        ("corrections.py", "_write_if_unchanged"),
        ("corrections.py", "_write_text"),
        ("corrections.py", "write_correction_handoff"),
        ("rules.py", "_append_jsonl_line"),
        ("rules.py", "_unlink_quietly"),
        ("rules.py", "prune_shape_rule_dispositions"),
        ("rules.py", "write_correction_batch"),
    }
)


def _settle(root: Path | None = None) -> None:
    """Drop every store set-up opened, so only the entry point can open one."""
    with facade_mod._RETAINED_LOCK:
        facade_mod._RETAINED.clear()
    gc.collect()
    if root is not None:
        live = [f for f in facade_mod._OPEN_FACADES if facade_mod._is_root_of(f, str(root))]
        assert not live, f"set-up left {len(live)} live store(s) on {root}"


@pytest.fixture(autouse=True)
def _fresh_stores(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Start with no store open, and keep none a step opens: only the entry point's own counts."""
    monkeypatch.setattr(facade_mod, "_RETAINED_MAX", 0)
    _settle()
    yield
    _settle()


@pytest.fixture
def reader(tmp_path: Path) -> Iterator[Any]:
    """A content reader whose store is dropped from the registry, so it owns no view."""
    store = facade_over(tmp_path)
    facade_mod._OPEN_FACADES.discard(store)
    yield store.content_reader()
    del store


def _assert_bound(writes: UnboundWrites) -> None:
    unbound = [w for w in writes.writes if w.site in _ROWS]
    assert not unbound, writes.describe()


def _git_init(root: Path) -> None:
    for args in (
        ["init", "-q", "-b", "develop"],
        ["config", "user.email", "test@example.com"],
        ["config", "user.name", "Test"],
    ):
        subprocess.run(["git", *args], cwd=root, check=True)
    (root / ".gitkeep").write_text("", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)


def _ctx(root: Path, config: dict[str, Any] | None, reader: Any) -> RunContext:
    ctx = RunContext(
        raw_root=root / "raw",
        wiki_root=root / "wiki",
        knowledge_root=root,
        dry_run=False,
        max_files=None,
        max_api_calls=None,
        max_runtime=3600,
        cluster_only=False,
        merge_only=False,
        strict_budget=False,
        batch_mode=None,
        retire=None,
        push_after_run=None,
        pull_before_run=None,
        projects_root=None,
        install_signal_handlers=False,
        changed_paths=None,
        full_compile=False,
        now=datetime.now(timezone.utc),
        heartbeat=None,
        out_run_stats=None,
    )
    ctx.config = config
    ctx.usage = TokenUsage()
    ctx.run_deadline = None
    ctx.content_reader = lambda: reader  # type: ignore[method-assign]
    return ctx


def _page(wiki: Path, filename: str, meta: dict[str, str]) -> None:
    wiki.mkdir(parents=True, exist_ok=True)
    lines = ["---", *(f"{k}: {v}" for k, v in meta.items()), "---", "", "Body.", ""]
    (wiki / filename).write_text("\n".join(lines), encoding="utf-8")


def _batch(*records: dict[str, Any], submitter: str) -> str:
    envelope = {
        "record": "batch",
        "schema_version": 1,
        "submitter": submitter,
        "batch_id": "20260806T030000Z-1a2b3c4d",
        "created_at": "2026-08-06T03:00:00Z",
    }
    return "\n".join(json.dumps(r) for r in (envelope, *records)) + "\n"


_CORRECTION_CONFIG: dict[str, Any] = {
    "librarian": {
        "hold_unscreened_raw": False,
        "corrections": {
            "fields": {
                "backlinks": {"shape": "list", "writers": ["graph-writer"]},
                "gmail_last_message_date": {"shape": "scalar", "writers": ["voltaire"]},
            }
        },
    }
}


def _correction(target: dict[str, Any], field: str, value: str, source: str) -> dict[str, Any]:
    return {
        "record": "correction",
        "target": target,
        "op": "add" if field == "backlinks" else "set",
        "field": field,
        "value": value,
        "source": source,
        "observed_at": "2026-08-06T03:00:00Z",
    }


def _correction_scenario(
    tmp_path: Path,
    reader: Any,
    *,
    submitter: str,
    record: dict[str, Any],
    dispositions: dict[str, int],
    git: bool = True,
) -> tuple[Path, Callable[[], None]]:
    if git:
        _git_init(tmp_path)
    _page(tmp_path / "wiki", "p.md", {"uid": "person-a", "type": "person", "name": "A"})
    batch_dir = tmp_path / "raw" / submitter
    batch_dir.mkdir(parents=True)
    batch = batch_dir / "20260806T030000Z-1a2b3c4d.jsonl"
    batch.write_text(_batch(record, submitter=submitter), encoding="utf-8")
    ctx = _ctx(tmp_path, _CORRECTION_CONFIG, reader)

    def run_() -> None:
        _run_correction_phase(ctx)
        assert ctx.corrections_summary is not None
        assert ctx.corrections_summary["dispositions"] == dispositions
        assert not batch.exists(), "the batch is retired once its record is terminal"

    return tmp_path, run_


def _applied(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    """An applied record: the page edit, the ledger append and the batch retirement."""
    return _correction_scenario(
        tmp_path,
        reader,
        submitter="graph-writer",
        record=_correction({"uid": "person-a"}, "backlinks", "company-b", "script:graph-writer"),
        dispositions={"applied": 1},
        git=False,
    )


def _parked(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    """A zero-match email handle: parked, so the parked store is written."""
    root, run_ = _correction_scenario(
        tmp_path,
        reader,
        submitter="voltaire",
        record=_correction(
            {"type": "person", "handle": {"email": "stranger@example.net"}},
            "gmail_last_message_date",
            "2026-08-06T03:00:00Z",
            "email:msg-1",
        ),
        dispositions={"parked": 1},
    )

    def checked() -> None:
        run_()
        assert len(load_parked_corrections(_rs(tmp_path / "wiki", "wiki_root"))) == 1

    return root, checked


def _handed_off(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    """A record naming a field no writer may set: raised, so the handoff note is written."""
    root, run_ = _correction_scenario(
        tmp_path,
        reader,
        submitter="graph-writer",
        record=_correction({"uid": "person-a"}, "not_a_declared_field", "x", "script:graph-writer"),
        dispositions={"raised-tier": 1},
    )

    def checked() -> None:
        run_()
        assert list((tmp_path / "raw" / "graph-writer").glob("*.md")), "the handoff note"

    return root, checked


_BASE_CORRECTION = {
    "target": {"type": "person", "handle": {"email": "$email"}},
    "op": "set",
    "field": "bounced",
    "value": "$status_date",
    "source": "script:test-rule",
    "observed_at": "$observed_at",
}


def _rule(tmp_path: Path, rule: dict[str, Any]) -> None:
    rules = tmp_path / "rules"
    rules.mkdir(parents=True, exist_ok=True)
    (rules / "r1.yaml").write_text(yaml.safe_dump(rule), encoding="utf-8")


def _raw_jsonl(tmp_path: Path, source: str, name: str, record: dict[str, Any]) -> Path:
    d = tmp_path / "raw" / source
    d.mkdir(parents=True, exist_ok=True)
    path = d / name
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    return path


def _own_reader(mp: pytest.MonkeyPatch, reader: Any) -> None:
    """Make the phase's own candidate reader one that owns no view.

    ``run_shape_rule_phase`` builds a content reader over the knowledge root, and that
    reader's store stays open for the phase: it would bind the writes whatever the entry
    point did. The entry point's own store must be the only owner.
    """
    mp.setattr(rules_mod, "content_reader_for", lambda *args, **kwargs: reader)


def _shape_emit(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    """An emit rule: the correction batch is written, the raw file retired, the ledgers
    appended and a disposition row past retention pruned. No history, so the raw file's
    retirement is the plain removal."""
    _rule(
        tmp_path,
        {
            "version": 1,
            "name": "contact-bounce",
            "mode": "live",
            "match": {"source": "delivery-monitor", "format": "jsonl"},
            "disposition": "emit",
            "correction": dict(_BASE_CORRECTION),
        },
    )
    raw = _raw_jsonl(
        tmp_path,
        "delivery-monitor",
        "20260806T140211Z-9f3ac1d2.jsonl",
        {
            "status": "bounced",
            "email": "alex@example.org",
            "status_date": "2026-08-06",
            "observed_at": "2026-08-06T14:01:55Z",
        },
    )
    (tmp_path / "wiki").mkdir()
    _wiki = resolve_store_arg(tmp_path / "wiki", "wiki_root")
    append_shape_rule_disposition_row(
        _wiki.store,
        {
            "schema_version": 1,
            "at": (datetime.now(timezone.utc) - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "source": "s",
            "source_ref": "s/old.jsonl",
            "key_fingerprint": "fp",
            "tier": None,
            "rule_id": None,
            "disposition": "no-match",
        },
        location=_wiki.location,
    )
    _own_reader(mp, reader)
    ctx = _ctx(tmp_path, None, reader)

    def run_() -> None:
        _run_shape_rule_phase(ctx)
        assert ctx.shape_rules_summary["dispositions"] == {"emit": 1}
        assert ctx.shape_rules_summary["disposition_rows_pruned"] == 1
        assert not raw.exists()
        assert list((tmp_path / "raw" / "delivery-monitor").glob("*.jsonl"))

    return tmp_path, run_


def _shape_retain(tmp_path: Path, reader: Any, mp: pytest.MonkeyPatch):
    """A retain rule: the file is marked compiled-exempt in the manifest."""
    _git_init(tmp_path)
    _rule(
        tmp_path,
        {
            "version": 1,
            "name": "daily-journal",
            "mode": "live",
            "match": {"source": "journal", "format": "jsonl"},
            "disposition": "retain",
        },
    )
    _raw_jsonl(tmp_path, "journal", "20260806T140211Z-9f3ac1d2.jsonl", {"k": "v"})
    (tmp_path / "wiki").mkdir()
    _own_reader(mp, reader)
    ctx = _ctx(tmp_path, None, reader)

    def run_() -> None:
        _run_shape_rule_phase(ctx)
        assert ctx.shape_rules_summary["dispositions"] == {"retain": 1}
        manifest = json.loads((tmp_path / COMPILED_EXEMPT_FILENAME).read_text(encoding="utf-8"))
        assert manifest["exempt"] == ["journal/20260806T140211Z-9f3ac1d2.jsonl"]

    return tmp_path, run_


Scenario = Callable[[Path, Any, pytest.MonkeyPatch], tuple[Path, Callable[[], None]]]

_SCENARIOS: dict[str, Scenario] = {
    "_run_correction_phase:applied": _applied,
    "_run_correction_phase:parked": _parked,
    "_run_correction_phase:handoff": _handed_off,
    "_run_shape_rule_phase:emit": _shape_emit,
    "_run_shape_rule_phase:retain": _shape_retain,
}

#: What each scenario must show on the unbound branch once the store is hidden: the
#: control only counts when it sees the rows the scenario is there to cover.
_EXPECTED_ROWS: dict[str, set[tuple[str, str]]] = {
    "_run_correction_phase:applied": {
        ("corrections.py", "_retire_batch"),
        ("corrections.py", "_write_if_unchanged"),
        ("corrections.py", "_append_jsonl_line"),
    },
    "_run_correction_phase:parked": {
        ("corrections.py", "_update_parked_corrections"),
        ("corrections.py", "_append_jsonl_line"),
    },
    "_run_correction_phase:handoff": {
        ("corrections.py", "write_correction_handoff"),
        ("compiled_exempt.py", "mark_exempt"),
    },
    "_run_shape_rule_phase:emit": {
        ("rules.py", "write_correction_batch"),
        ("rules.py", "_unlink_quietly"),
        ("rules.py", "_append_jsonl_line"),
        ("rules.py", "prune_shape_rule_dispositions"),
    },
    "_run_shape_rule_phase:retain": {("compiled_exempt.py", "mark_exempt")},
}


@pytest.mark.parametrize("name", list(_SCENARIOS))
def test_entry_point_writes_are_bound(
    name: str, tmp_path: Path, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, run_ = _SCENARIOS[name](tmp_path, reader, monkeypatch)
    _settle(root)
    with record_unbound_writes() as writes:
        run_()
    _assert_bound(writes)


@pytest.mark.parametrize("name", list(_SCENARIOS))
def test_negative_control_unowned_views_are_seen_unbound(
    name: str, tmp_path: Path, reader: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no store owning any view, the same run writes unbound, and the recorder says so."""
    root, run_ = _SCENARIOS[name](tmp_path, reader, monkeypatch)
    _settle(root)
    original = wiki_dir.DirView._access

    def _unowned(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        return dataclasses.replace(original(self, *args, **kwargs), facade=None)

    monkeypatch.setattr(wiki_dir.DirView, "_access", _unowned)
    with refusal_off(), record_unbound_writes() as writes:
        run_()
    seen = {w.site for w in writes.writes}
    missing = _EXPECTED_ROWS[name] - seen
    assert (
        not missing
    ), f"the control did not see {sorted(missing)}: it cannot fail\n{writes.describe()}"
