# SPDX-License-Identifier: Apache-2.0
"""``write_pending_merge``'s audit-on-touch hook (issue athenaeum#1627 plan
step 3): every page in ``sources`` is re-audited before the proposal block
is written. All fixtures — no live client, no live knowledge store.
"""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from athenaeum.audit import AUDIT_VERSION
from athenaeum.audit_on_touch import AuditOnTouchCounters, audit_on_touch
from athenaeum.models import parse_frontmatter
from athenaeum.pending_merges import write_pending_merge
from tests.conftest import FakeLLMClient
from tests.store_support import queue_store


@pytest.fixture
def tmp_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A ``wiki/`` directory under its own knowledge root, so a store can own it."""
    wiki = tmp_path_factory.mktemp("kr") / "wiki"
    wiki.mkdir()
    return wiki


def _write_source(path: Path, *, uid: str, name: str, body: str = "body text.\n") -> None:
    path.write_text(
        f"---\nuid: {uid}\nname: {name}\ntype: feedback\n---\n{body}",
        encoding="utf-8",
    )


def _responder(**kwargs: Any) -> str:
    return json.dumps(
        {
            "valid_from": {"value": "2026-01-01"},
            "retirement_candidate": False,
            "retirement_reason": "",
        }
    )


def test_audits_each_source_before_writing_the_block(tmp_path: Path) -> None:
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "u1-alpha.md"
    src_b = tmp_path / "u2-beta.md"
    _write_source(src_a, uid="u1", name="alpha")
    _write_source(src_b, uid="u2", name="beta")

    client = FakeLLMClient(responder=_responder)
    counters = AuditOnTouchCounters()

    write_pending_merge(
        merges, store=queue_store(merges),
        audit=audit_on_touch,
        merge_target_name="alpha",
        sources=[str(src_a), str(src_b)],
        rationale="test merge",
        draft_merged_body="merged draft",
        confidence=0.9,
        audit_client=client,
        audit_model="claude-haiku-4-5-20251001",
        audit_counters=counters,
    )

    assert counters.audited == 2
    assert counters.coordinates_filled == 2

    meta_a, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
    meta_b, _ = parse_frontmatter(src_b.read_text(encoding="utf-8"))
    assert meta_a["audit_version"] == AUDIT_VERSION
    assert meta_a["valid_from"] == "2026-01-01"
    assert meta_b["audit_version"] == AUDIT_VERSION
    assert meta_b["valid_from"] == "2026-01-01"

    # The proposal block was still written normally.
    assert merges.exists()
    assert "alpha" in merges.read_text(encoding="utf-8")


def test_fresh_source_is_skipped_and_counted(tmp_path: Path) -> None:
    merges = tmp_path / "_pending_merges.md"
    now = datetime(2026, 9, 15, 12, 0, 0, tzinfo=timezone.utc)
    recent = (now - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    src_a = tmp_path / "u1-alpha.md"
    src_a.write_text(
        f"---\nuid: u1\nname: alpha\ntype: feedback\nlast_audited: '{recent}'\n---\nbody\n",
        encoding="utf-8",
    )

    client = FakeLLMClient(responder=_responder)
    counters = AuditOnTouchCounters()

    write_pending_merge(
        merges, store=queue_store(merges),
        audit=audit_on_touch,
        merge_target_name="alpha",
        sources=[str(src_a)],
        rationale="test merge",
        draft_merged_body="merged draft",
        confidence=0.9,
        audit_client=client,
        audit_model="claude-haiku-4-5-20251001",
        audit_counters=counters,
        audit_now=lambda: now,
    )

    assert client.calls == []
    assert counters.skipped_fresh == 1
    assert counters.audited == 0


def test_no_audit_client_still_writes_the_block(tmp_path: Path) -> None:
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "u1-alpha.md"
    _write_source(src_a, uid="u1", name="alpha")
    counters = AuditOnTouchCounters()

    block = write_pending_merge(
        merges, store=queue_store(merges),
        audit=audit_on_touch,
        merge_target_name="alpha",
        sources=[str(src_a)],
        rationale="test merge",
        draft_merged_body="merged draft",
        confidence=0.9,
        audit_client=None,
        audit_counters=counters,
    )

    assert block  # the proposal still wrote normally
    assert counters.skipped_unavailable == 1
    meta_a, _ = parse_frontmatter(src_a.read_text(encoding="utf-8"))
    assert "last_audited" not in meta_a


def test_audit_counters_none_disables_the_hook_entirely(tmp_path: Path) -> None:
    """Every pre-athenaeum#1627 caller (``merge.py``, ``reasoning_screens.py``,
    ``name_structure.py``, ``_cmd_merges.py``) passes no audit_* kwargs at
    all -- must be byte-identical to before this issue."""
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "u1-alpha.md"
    _write_source(src_a, uid="u1", name="alpha")
    before = src_a.read_text(encoding="utf-8")

    write_pending_merge(
        merges, store=queue_store(merges),
        merge_target_name="alpha",
        sources=[str(src_a)],
        rationale="test merge",
        draft_merged_body="merged draft",
        confidence=0.9,
    )

    assert src_a.read_text(encoding="utf-8") == before


def test_unreadable_source_is_skipped_not_raised(tmp_path: Path) -> None:
    merges = tmp_path / "_pending_merges.md"
    missing = tmp_path / "does-not-exist.md"
    client = FakeLLMClient(responder=_responder)
    counters = AuditOnTouchCounters()

    block = write_pending_merge(
        merges, store=queue_store(merges),
        audit=audit_on_touch,
        merge_target_name="alpha",
        sources=[str(missing)],
        rationale="test merge",
        draft_merged_body="merged draft",
        confidence=0.9,
        audit_client=client,
        audit_model="claude-haiku-4-5-20251001",
        audit_counters=counters,
    )

    assert block
    assert counters.is_zero
    assert client.calls == []


def test_no_audit_step_means_no_audit(tmp_path: Path) -> None:
    """The writer has no audit step of its own (athenaeum#3333)."""
    merges = tmp_path / "_pending_merges.md"
    src_a = tmp_path / "u1-alpha.md"
    _write_source(src_a, uid="u1", name="alpha")
    before = src_a.read_text(encoding="utf-8")
    client = FakeLLMClient(responder=_responder)
    counters = AuditOnTouchCounters()

    write_pending_merge(
        merges, store=queue_store(merges),
        merge_target_name="alpha",
        sources=[str(src_a)],
        rationale="test merge",
        draft_merged_body="merged draft",
        confidence=0.9,
        audit_client=client,
        audit_counters=counters,
    )

    assert client.calls == []
    assert counters.is_zero
    assert src_a.read_text(encoding="utf-8") == before


def _named(node: ast.AST, name: str) -> bool:
    return (isinstance(node, ast.Name) and node.id == name) or (
        isinstance(node, ast.Attribute) and node.attr == name
    )


def _writer_uses(source: str) -> tuple[int, list[int]]:
    """How many calls of ``write_pending_merge`` *source* makes, and the lines that break
    the rule: a call without ``audit=audit_on_touch``, an import under another name, or
    a use that is not a call (which could be called later without the audit step)."""
    tree = ast.parse(source)
    calls = 0
    bad: list[int] = []
    called: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            if any(a.name == "write_pending_merge" and a.asname for a in node.names):
                bad.append(node.lineno)
        elif isinstance(node, ast.Call) and _named(node.func, "write_pending_merge"):
            calls += 1
            called.add(id(node.func))
            passed = [k.value for k in node.keywords if k.arg == "audit"]
            if not any(_named(value, "audit_on_touch") for value in passed):
                bad.append(node.lineno)
    bad += [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, (ast.Name, ast.Attribute))
        and _named(node, "write_pending_merge")
        and id(node) not in called
    ]
    return calls, sorted(bad)


def test_every_caller_in_src_passes_the_audit_step() -> None:
    """A caller that leaves ``audit`` out would queue proposals about unaudited pages
    without saying so (athenaeum#3333)."""
    src = Path(__file__).resolve().parent.parent / "src" / "athenaeum"
    calls = 0
    offenders: list[str] = []
    for path in sorted(src.rglob("*.py")):
        found, bad = _writer_uses(path.read_text(encoding="utf-8"))
        calls += found
        offenders += [f"{path.relative_to(src)}:{line}" for line in bad]

    assert calls >= 7  # the scan still finds the callers
    assert offenders == []


@pytest.mark.parametrize(
    "source",
    [
        "write_pending_merge(p, store=s)",
        "pending_merges.write_pending_merge(p, audit=None)",
        "from athenaeum.pending_merges import write_pending_merge as w",
        "later = write_pending_merge",
    ],
)
def test_the_caller_scan_catches_a_missing_audit_step(source: str) -> None:
    assert _writer_uses(source)[1] == [1]
