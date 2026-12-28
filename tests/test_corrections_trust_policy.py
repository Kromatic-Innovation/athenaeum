# SPDX-License-Identifier: Apache-2.0
"""The corrections applier and the trust policy (athenaeum#4177).

The two files under ``tests/fixtures/corrections_trust_policy`` were recorded
from the applier before it could ask a policy. They say what athenaeum's own
rules decide, so they are not regenerated to make a change pass.
"""

from __future__ import annotations

import io
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from athenaeum import corrections
from athenaeum import trust_policy as tp
from athenaeum.answer_ingest import ingest_answers
from athenaeum.cli import main
from athenaeum.corrections import (
    correction_ref,
    process_batch_file,
    process_correction_record,
    run_correction_phase,
    run_trust_dryrun,
)
from athenaeum.librarian import _run_correction_phase
from athenaeum.models import parse_frontmatter
from athenaeum.precedence import SOURCE_PRECEDENCE_TIERS
from athenaeum.request_context import current_caller
from tests.reader_support import reader_over
from tests.store_support import wiki_index
from tests.test_librarian_corrections import _make_ctx

FIXTURES = Path(__file__).parent / "fixtures" / "corrections_trust_policy"
SOURCE_TYPES = tuple(token for tier in SOURCE_PRECEDENCE_TIERS for token in tier)
PAGE_UPDATED = "2026-06-15"
#: The incoming date against the page's, and whether the page has a date at all.
DATES: dict[str, tuple[str | None, bool]] = {
    "before": ("2026-06-14", True),
    "equal": (PAGE_UPDATED, True),
    "after": ("2026-06-16", True),
    "missing": (None, True),
    "page-undated": (PAGE_UPDATED, False),
}
FIELDS = {"set": "job_title", "remove": "skills"}
VALUES = {"set": "New title", "remove": "old-skill"}
EDGES = [
    {"domain": {"entity_type": "person"}, "over": "script", "under": "user"},
    {"domain": {"field": "job_title"}, "over": "claude", "under": "linkedin"},
    {"over": "wikipedia", "under": "agent-observed"},
    {"over": "agent-observed", "under": "wikipedia"},
    {"domain": {"field": "skills"}, "over": "api:new-ref", "under": "twitter"},
    {"over": "user", "under": "model-prior"},
]


def _config(*, edges: bool) -> dict[str, Any]:
    librarian: dict[str, Any] = {
        "corrections": {
            "fields": {
                "job_title": {"shape": "scalar", "writers": ["feed"]},
                "skills": {"shape": "list", "writers": ["feed"]},
            }
        }
    }
    if edges:
        librarian["source_trust_enabled"] = True
        librarian["source_trust_edges"] = EDGES
    return {"librarian": librarian}


def _page_uid(existing: str, dated: bool) -> str:
    return f"person-{existing}-{'dated' if dated else 'undated'}"


def _write_pages(wiki: Path) -> None:
    wiki.mkdir(parents=True)
    for existing in SOURCE_TYPES:
        for dated in (True, False):
            uid = _page_uid(existing, dated)
            lines = [
                "---",
                f"uid: {uid}",
                "type: person",
                f"name: Pat {existing} {dated}",
                *([f"updated: '{PAGE_UPDATED}'"] if dated else []),
                "job_title: Old title",
                "skills:",
                "  - old-skill",
                "field_sources:",
                f"  job_title: '{existing}:old-ref'",
                "  skills:",
                "    - value: old-skill",
                f"      source: '{existing}:old-ref'",
                "---",
                "",
                "Body.",
                "",
            ]
            (wiki / f"{uid}.md").write_text("\n".join(lines), encoding="utf-8")


def build_table(
    root: Path, open_store: Any, config_extra: dict[str, Any] | None = None, **kwargs: Any
) -> list[str]:
    """One line per case: what the applier decided, and the reason it gave.

    *config_extra* is merged into the configuration, and *kwargs* go to
    :func:`process_correction_record`.
    """
    wiki = root / "wiki"
    _write_pages(wiki)
    store = open_store(root)
    index = wiki_index(wiki, reader=reader_over(root))
    envelope = {"schema_version": 1, "submitter": "feed", "defaults": {}}
    lines: list[str] = []
    for edges in (False, True):
        config = {**_config(edges=edges), **(config_extra or {})}
        for operation, field in FIELDS.items():
            for incoming in SOURCE_TYPES:
                for existing in SOURCE_TYPES:
                    for date_case, (observed_at, dated) in DATES.items():
                        record = {
                            "record": "correction",
                            "target": {"uid": _page_uid(existing, dated)},
                            "op": operation,
                            "field": field,
                            "value": VALUES[operation],
                            "source": f"{incoming}:new-ref",
                        }
                        if observed_at is not None:
                            record["observed_at"] = observed_at
                        result = process_correction_record(
                            record,
                            envelope,
                            index=index,
                            store=store,
                            registry_entities={},
                            config=config,
                            dry_run=True,
                            **kwargs,
                        )
                        case = "|".join(
                            [
                                operation,
                                "edges" if edges else "plain",
                                incoming,
                                existing,
                                date_case,
                            ]
                        )
                        lines.append(f"{case}\t{result.disposition}\t{result.reason}")
    return lines


def _recorded_table() -> list[str]:
    return (FIXTURES / "table.tsv").read_text(encoding="utf-8").splitlines()


def test_the_table_is_what_was_recorded(tmp_path: Path, open_test_store: Any) -> None:
    assert build_table(tmp_path, open_test_store) == _recorded_table()


def _write_dryrun_store(root: Path) -> None:
    """A knowledge root with edges on file (flag off) and one batch."""
    _write_pages(root / "wiki")
    config = _config(edges=True)
    config["librarian"]["source_trust_enabled"] = False
    # JSON is YAML.
    (root / "athenaeum.yaml").write_text(json.dumps(config), encoding="utf-8")
    raw = root / "raw" / "feed"
    raw.mkdir(parents=True)
    envelope = {
        "record": "batch",
        "schema_version": 1,
        "submitter": "feed",
        "batch_id": "20260806T030000Z-1a2b3c4d",
        "created_at": "2026-08-06T03:00:00Z",
    }
    lines = [json.dumps(envelope)]
    for operation, incoming, existing in [
        ("set", "script", "user"),
        ("set", "claude", "linkedin"),
        ("set", "wikipedia", "agent-observed"),
        ("set", "user", "model-prior"),
        ("remove", "script", "user"),
        ("remove", "api", "twitter"),
        ("remove", "wikipedia", "agent-observed"),
    ]:
        record = {
            "record": "correction",
            "target": {"uid": _page_uid(existing, True)},
            "op": operation,
            "field": FIELDS[operation],
            "value": VALUES[operation],
            "source": f"{incoming}:new-ref",
            "observed_at": "2026-06-16",
        }
        lines.append(json.dumps(record))
    (raw / "20260806T030000Z-1a2b3c4d.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")


def dryrun_output(root: Path) -> str:
    """``corrections-trust-dryrun --json``, with the temporary root named ``<ROOT>``."""
    _write_dryrun_store(root)
    out = io.StringIO()
    with redirect_stdout(out):
        assert main(["corrections-trust-dryrun", "--path", str(root), "--json"]) == 0
    return out.getvalue().replace(str(root.resolve()), "<ROOT>")


def test_the_dryrun_report_is_what_was_recorded(tmp_path: Path) -> None:
    recorded = (FIXTURES / "trust_dryrun.json").read_text(encoding="utf-8")
    assert dryrun_output(tmp_path) == recorded


# ---------------------------------------------------------------------------
# A policy, and ways to run the applier with one
# ---------------------------------------------------------------------------


def answer(relation: str, reason: str = "because") -> Callable[[Any], Any]:
    return lambda q: SimpleNamespace(relation=relation, reason=reason)


class Policy:
    """Records every question; *reply* decides what comes back."""

    interface_version = 1

    def __init__(self, reply: Callable[[Any], Any] = lambda q: None) -> None:
        self.reply = reply
        self.questions: list[Any] = []

    def compare(self, q: tp.SourceQuestion) -> Any:
        self.questions.append(q)
        return self.reply(q)


def trust_run(policy: Any, mode: str = "active") -> tp.TrustPolicyRun:
    methods = tp.implemented_methods(policy)
    return tp.TrustPolicyRun(tp.LoadedTrustPolicy("test-policy", policy, mode, 1, methods))


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch) -> Callable[..., list[Any]]:
    """Install a policy as ``test-policy``; returns one entry per factory call."""

    def _install(policy: Any) -> list[Any]:
        calls: list[Any] = []

        def factory(options: Any) -> Any:
            calls.append(options)
            return policy

        entry = SimpleNamespace(name="test-policy", value="pkg:factory", load=lambda: factory)
        monkeypatch.setattr(tp, "_entry_points", lambda: [entry])
        return calls

    return _install


def selected(mode: str | None = "active") -> dict[str, Any]:
    section: dict[str, Any] = {"provider": "test-policy"}
    if mode is not None:
        section["mode"] = mode
    return {"trust_policy": section}


@pytest.fixture
def late(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[Any], None]]:
    """A reply that is over a short time limit; released at teardown."""
    monkeypatch.setattr(tp, "COMPARE_TIME_LIMIT_SECONDS", 0.02)
    release = threading.Event()
    yield lambda q: release.wait(30) and None
    release.set()


FIELDS_CONFIG = {
    "job_title": {"shape": "scalar", "writers": ["feed"]},
    "skills": {"shape": "list", "writers": ["feed"]},
    "verified": {"shape": "scalar", "writers": ["feed"], "monotone": True},
    "domains": {"shape": "list", "writers": ["feed"], "monotone": True},
}


def config_with(**librarian: Any) -> dict[str, Any]:
    corrections_cfg = {"fields": FIELDS_CONFIG, **librarian.pop("corrections", {})}
    return {"librarian": {"corrections": corrections_cfg, **librarian}}


def write_page(wiki: Path, source: Any = "api:old-ref", uid: str = "person-a") -> Path:
    wiki.mkdir(parents=True, exist_ok=True)
    meta = {
        "uid": uid,
        "type": "person",
        "name": "Pat Example",
        "updated": PAGE_UPDATED,
        "job_title": "Old title",
        "skills": ["old-skill"],
        "verified": True,
        "domains": ["example.com"],
        "field_sources": {
            "job_title": source,
            "skills": [{"value": "old-skill", "source": source}],
        },
        "source": source,
    }
    page = wiki / f"{uid}.md"
    page.write_text(f"---\n{yaml.safe_dump(meta)}---\n\nBody.\n", encoding="utf-8")
    return page


def record(op: str = "set", source: Any = "claude:new-ref", **extra: Any) -> dict[str, Any]:
    field = FIELDS["remove" if op in ("remove", "add") else "set"]
    base = {
        "record": "correction",
        "target": {"uid": "person-a"},
        "op": op,
        "field": field,
        "value": VALUES.get(op, "new-skill"),
        "source": source,
        "observed_at": "2026-06-16",
    }
    return {**base, **extra}


def decide(
    root: Path,
    open_store: Any,
    rec: dict[str, Any],
    run: tp.TrustPolicyRun | None,
    *,
    existing: Any = "api:old-ref",
    config: dict[str, Any] | None = None,
    envelope: dict[str, Any] | None = None,
    **kwargs: Any,
) -> corrections.CorrectionRecordResult:
    wiki = root / "wiki"
    write_page(wiki, existing)
    return process_correction_record(
        rec,
        {"schema_version": 1, "submitter": "feed", "defaults": {}, **(envelope or {})},
        index=wiki_index(wiki, reader=reader_over(root)),
        store=open_store(root),
        registry_entities={},
        config=config or config_with(),
        trust_run=run,
        **{"dry_run": True, **kwargs},
    )


BATCH_ID = "20260806T030000Z-1a2b3c4d"


def write_batch(root: Path, *records: Any, name: str = BATCH_ID) -> Path:
    raw = root / "raw" / "feed"
    raw.mkdir(parents=True, exist_ok=True)
    envelope = {
        "record": "batch",
        "schema_version": 1,
        "submitter": "feed",
        "batch_id": name,
        "created_at": "2026-08-06T03:00:00Z",
    }
    lines = [r if isinstance(r, str) else json.dumps(r) for r in (envelope, *records)]
    path = raw / f"{name}.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def phase(root: Path, open_store: Any, config: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    return run_correction_phase(
        raw_store=open_store.for_directory(root / "raw").store,
        wiki_store=open_store.for_directory(root / "wiki").store,
        knowledge_store=open_store(root),
        index=wiki_index(root / "wiki", reader=reader_over(root)),
        config=config,
        escalate_one=lambda result, outcome: True,
        **kwargs,
    )


def librarian_phase(root: Path, config: dict[str, Any]) -> str:
    """The phase as ``athenaeum run`` calls it; the pending-questions text."""
    _run_correction_phase(_make_ctx(root, config))
    pending = root / "wiki" / "_pending_questions.md"
    return pending.read_text(encoding="utf-8") if pending.exists() else ""


# ---------------------------------------------------------------------------
# The default is unchanged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["shadow", "active"])
def test_a_policy_with_no_opinion_gives_the_recorded_table(
    tmp_path: Path, open_test_store: Any, mode: str
) -> None:
    policy = Policy()
    table = build_table(tmp_path, open_test_store, trust_run=trust_run(policy, mode))
    assert table == _recorded_table()
    assert {q.operation for q in policy.questions} == {"set", "remove"}


def test_the_table_detects_a_policy_that_changes_answers(
    tmp_path: Path, open_test_store: Any
) -> None:
    run = trust_run(Policy(answer("incomparable")))
    assert build_table(tmp_path, open_test_store, trust_run=run) != _recorded_table()


# ---------------------------------------------------------------------------
# When athenaeum does not ask
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op", ["set", "remove"])
def test_an_ordinary_change_is_asked_once(tmp_path: Path, open_test_store: Any, op: str) -> None:
    """The control for the zero-call tests below."""
    policy = Policy()
    decide(tmp_path, open_test_store, record(op), trust_run(policy))
    assert len(policy.questions) == 1


@pytest.mark.parametrize("section", [{}, {"trust_policy": {"provider": "builtin"}}])
def test_builtin_is_never_asked(
    tmp_path: Path, open_test_store: Any, install: Any, section: dict[str, Any]
) -> None:
    policy = Policy()
    factory_calls = install(policy)
    write_page(tmp_path / "wiki")
    write_batch(tmp_path, record("set"), record("remove"))
    summary = phase(tmp_path, open_test_store, {**config_with(), **section})
    assert policy.questions == [] and factory_calls == []
    assert "trust_policy" not in summary


@pytest.mark.parametrize(
    "rec",
    [
        record("set", value="Old title"),
        record("add", value="old-skill"),
        record("remove", value="never-there"),
    ],
    ids=["identical", "already-present", "already-absent"],
)
def test_no_change_is_not_asked(tmp_path: Path, open_test_store: Any, rec: dict[str, Any]) -> None:
    policy = Policy()
    assert decide(tmp_path, open_test_store, rec, trust_run(policy)).disposition == "noop"
    assert policy.questions == []


@pytest.mark.parametrize(
    "rec",
    [record("set", field="nickname"), record("add", value="new-skill")],
    ids=["no-existing-value", "list-addition"],
)
def test_nothing_to_compare_is_not_asked(
    tmp_path: Path, open_test_store: Any, rec: dict[str, Any]
) -> None:
    policy = Policy()
    fields = {**FIELDS_CONFIG, "nickname": {"shape": "scalar", "writers": ["feed"]}}
    config = config_with(corrections={"fields": fields})
    result = decide(tmp_path, open_test_store, rec, trust_run(policy), config=config)
    assert result.disposition == "applied"
    assert policy.questions == []


@pytest.mark.parametrize(
    "rec",
    [
        record("set", field="verified", value=False),
        record("set", field="verified", value="yes"),
        record("remove", field="domains", value="example.com"),
    ],
    ids=["unset", "set", "remove"],
)
def test_a_one_way_flag_is_not_asked(
    tmp_path: Path, open_test_store: Any, rec: dict[str, Any]
) -> None:
    policy = Policy()
    decide(tmp_path, open_test_store, rec, trust_run(policy))
    assert policy.questions == []


@pytest.mark.parametrize("op", ["set", "remove"])
def test_a_ratified_correction_is_not_asked(tmp_path: Path, open_test_store: Any, op: str) -> None:
    policy = Policy(answer("incomparable"))
    result = decide(
        tmp_path,
        open_test_store,
        record(op, "user:pending-question:q1"),
        trust_run(policy),
        ratified_source="user:pending-question:q1",
    )
    assert result.disposition == "applied"
    assert policy.questions == []


@pytest.mark.parametrize("op", ["set", "remove"])
@pytest.mark.parametrize("existing", ["user:old-ref", "witnessed:old-ref"])
def test_a_rule_compiled_correction_of_a_persons_value_is_not_asked(
    tmp_path: Path, open_test_store: Any, op: str, existing: str
) -> None:
    policy = Policy(answer("outranks"))
    rec = record(op, "script:new-ref", rule_origin="a-rule")
    result = decide(tmp_path, open_test_store, rec, trust_run(policy), existing=existing)
    assert result.disposition == "deferred-lower-precedence"
    assert policy.questions == []
    # The control: the same rule against a machine's value is asked.
    decide(tmp_path, open_test_store, rec, trust_run(policy))
    assert len(policy.questions) == 1


@pytest.mark.parametrize(
    ("rec", "envelope"),
    [
        (record("set"), {"submitter": "stranger"}),
        (record("remove"), {"submitter": "stranger"}),
        (record("set", field="not-allowed"), {}),
    ],
    ids=["writer-set", "writer-remove", "field"],
)
def test_a_refused_record_is_not_asked(
    tmp_path: Path, open_test_store: Any, rec: dict[str, Any], envelope: dict[str, Any]
) -> None:
    policy = Policy()
    result = decide(tmp_path, open_test_store, rec, trust_run(policy), envelope=envelope)
    assert result.disposition == "raised-tier"
    assert policy.questions == []


# ---------------------------------------------------------------------------
# Shadow
# ---------------------------------------------------------------------------


def _raise(q: Any) -> None:
    raise KeyError("boom")


def _mutate(q: tp.SourceQuestion) -> Any:
    for side in (q.incoming, q.existing):
        if isinstance(side, dict):
            side["type"] = "user"
            side["ref"] = "changed"
    return None


SHADOW_REPLIES: dict[str, Callable[[Any], Any] | None] = {
    "outranks": answer("outranks"),
    "outranked": answer("outranked"),
    "equal": answer("equal"),
    "incomparable": answer("incomparable"),
    "raises": _raise,
    "invalid": answer("sideways"),
    "slow": None,
    "mutates": _mutate,
}


def _shadow_batch(root: Path, open_store: Any, run: tp.TrustPolicyRun | None) -> Any:
    incoming = {"type": "api", "ref": "new-ref"}
    write_page(root / "wiki", {"type": "claude", "ref": "old-ref"})
    page_b = write_page(root / "wiki", {"type": "user", "ref": "old-ref"}, uid="person-b")
    on_b = {"target": {"uid": "person-b"}}
    batch = write_batch(
        root,
        record("set", incoming),
        record("remove", incoming),
        record("set", incoming, **on_b),
        record("remove", incoming, **on_b),
    )
    outcome = process_batch_file(
        batch,
        json.loads(batch.read_text().splitlines()[0]),
        "feed",
        index=wiki_index(root / "wiki", reader=reader_over(root)),
        store=open_store(root),
        config=config_with(),
        trust_run=run,
    )
    return (
        [(r.disposition, r.reason) for r in outcome.results],
        parse_frontmatter((root / "wiki" / "person-a.md").read_text())[0],
        parse_frontmatter(page_b.read_text())[0],
    )


@pytest.mark.parametrize("name", list(SHADOW_REPLIES))
def test_shadow_changes_nothing(
    tmp_path: Path,
    open_test_store: Any,
    monkeypatch: pytest.MonkeyPatch,
    late: Callable[[Any], None],
    name: str,
) -> None:
    reply = SHADOW_REPLIES[name]
    if reply is None:
        # Each call is late, and over before the next comparison.
        real = tp.TrustPolicyRun.compare

        def compare(self: tp.TrustPolicyRun, q: tp.SourceQuestion) -> tp.CompareReply:
            if self._late_call is not None:
                self._late_call.join()
            return real(self, q)

        monkeypatch.setattr(tp.TrustPolicyRun, "compare", compare)

        def reply(q: Any) -> None:
            time.sleep(0.5)

    else:
        monkeypatch.setattr(tp, "COMPARE_TIME_LIMIT_SECONDS", 2.0)
    policy = Policy(reply)
    builtin = _shadow_batch(tmp_path / "builtin", open_test_store, None)
    run = trust_run(policy, "shadow")
    assert _shadow_batch(tmp_path / "shadow", open_test_store, run) == builtin
    assert {q.operation for q in policy.questions} == {"set", "remove"}
    assert run.counts["asked"] == len(policy.questions) >= 2
    if name in ("raises", "invalid", "slow"):
        # All four comparisons failed; a fourth late call is never started.
        assert run.counts["failed"] == 4


# ---------------------------------------------------------------------------
# Active: what an answer does
# ---------------------------------------------------------------------------

WEAK, STRONG = "claude", "api"


@pytest.mark.parametrize("op", ["set", "remove"])
@pytest.mark.parametrize(
    ("relation", "incoming", "existing", "disposition"),
    [
        ("outranks", WEAK, STRONG, "applied"),
        ("outranked", STRONG, WEAK, "deferred-lower-precedence"),
        ("incomparable", STRONG, WEAK, "escalated"),
        ("equal", WEAK, STRONG, "applied"),
    ],
)
def test_an_active_answer_decides(
    tmp_path: Path,
    open_test_store: Any,
    op: str,
    relation: str,
    incoming: str,
    existing: str,
    disposition: str,
) -> None:
    rec = record(op, f"{incoming}:new-ref")
    run = trust_run(Policy(answer(relation, "the steward says so")))
    result = decide(tmp_path, open_test_store, rec, run, existing=f"{existing}:old-ref")
    assert (result.disposition, result.reason) == (
        disposition,
        "trust policy: the steward says so",
    )


@pytest.mark.parametrize(
    ("observed_at", "disposition"),
    [
        ("2026-06-16", "applied"),
        ("2026-06-14", "deferred-lower-precedence"),
        (PAGE_UPDATED, "escalated"),
    ],
)
def test_equal_on_a_set_is_the_date_tie_break(
    tmp_path: Path, open_test_store: Any, observed_at: str, disposition: str
) -> None:
    rec = record("set", f"{STRONG}:new-ref", observed_at=observed_at)
    run = trust_run(Policy(answer("equal")))
    result = decide(tmp_path, open_test_store, rec, run, existing=f"{WEAK}:old-ref")
    assert result.disposition == disposition


class NoCompare:
    interface_version = 1

    def suggest_answerers(self, q: Any) -> list[str]:
        return []


@pytest.mark.parametrize("policy", [Policy(), NoCompare()], ids=["none", "no-compare"])
@pytest.mark.parametrize("op", ["set", "remove"])
@pytest.mark.parametrize(("incoming", "existing"), [(WEAK, STRONG), (STRONG, WEAK)])
def test_no_opinion_leaves_athenaeums_decision(
    tmp_path: Path, open_test_store: Any, policy: Any, op: str, incoming: str, existing: str
) -> None:
    rec = record(op, f"{incoming}:new-ref")
    own = decide(tmp_path, open_test_store, rec, None, existing=f"{existing}:old-ref")
    asked = decide(
        tmp_path, open_test_store, rec, trust_run(policy), existing=f"{existing}:old-ref"
    )
    assert (asked.disposition, asked.reason) == (own.disposition, own.reason)


# ---------------------------------------------------------------------------
# Active: a failed call
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op", ["set", "remove"])
@pytest.mark.parametrize(
    ("kind", "error"),
    [
        ("raises", "KeyError"),
        ("bad-relation", "InvalidTrustPolicyAnswer"),
        ("bad-reason", "InvalidTrustPolicyAnswer"),
        ("not-an-answer", "InvalidTrustPolicyAnswer"),
        ("late", "TimeoutError"),
    ],
)
def test_an_active_failure_asks_a_person_only_where_athenaeum_would_apply(
    tmp_path: Path,
    open_test_store: Any,
    late: Callable[[Any], None],
    op: str,
    kind: str,
    error: str,
) -> None:
    replies = {
        "raises": _raise,
        "bad-relation": answer("sideways"),
        "bad-reason": lambda q: SimpleNamespace(relation="equal", reason=None),
        "not-an-answer": lambda q: "outranks",
        "late": late,
    }
    applying = decide(
        tmp_path,
        open_test_store,
        record(op, f"{STRONG}:new-ref"),
        trust_run(Policy(replies[kind])),
        existing=f"{WEAK}:old-ref",
    )
    assert (applying.disposition, applying.reason) == (
        "escalated",
        f"trust policy failed: {error}",
    )
    deferring = record(op, f"{WEAK}:new-ref")
    own = decide(tmp_path, open_test_store, deferring, None)
    failed = decide(tmp_path, open_test_store, deferring, trust_run(Policy(replies[kind])))
    assert own.disposition == "deferred-lower-precedence"
    assert (failed.disposition, failed.reason) == (own.disposition, own.reason)


def test_an_active_failure_leaves_an_escalation_as_it_was(
    tmp_path: Path, open_test_store: Any
) -> None:
    rec = record("set", f"{STRONG}:new-ref", observed_at=PAGE_UPDATED)
    result = decide(tmp_path, open_test_store, rec, trust_run(Policy(_raise)))
    assert (result.disposition, result.reason) == (
        "escalated",
        "equal rank, indistinguishable dates",
    )


def test_after_three_late_calls_the_policy_is_not_asked_again(
    tmp_path: Path, open_test_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tp, "COMPARE_TIME_LIMIT_SECONDS", 0.02)
    policy = Policy(lambda q: time.sleep(0.5))
    run = trust_run(policy)
    rec = record("set", f"{STRONG}:new-ref")
    for _ in range(5):
        result = decide(tmp_path, open_test_store, rec, run, existing=f"{WEAK}:old-ref")
        assert result.reason == "trust policy failed: TimeoutError"
        if run._late_call is not None:
            run._late_call.join()
    assert len(policy.questions) == 3
    assert run.counts == {"asked": 3, "failed": 5, "late": 3}


def test_no_call_starts_while_a_late_one_runs(
    tmp_path: Path, open_test_store: Any, late: Callable[[Any], None]
) -> None:
    policy = Policy(late)
    run = trust_run(policy)
    for _ in range(2):
        decide(tmp_path, open_test_store, record("set"), run)
    assert len(policy.questions) == 1
    assert run.counts == {"asked": 1, "failed": 2, "late": 1}


def test_the_call_runs_on_a_daemon_thread_with_the_callers_identity(
    tmp_path: Path, open_test_store: Any
) -> None:
    seen: list[Any] = []

    def reply(q: Any) -> None:
        worker = threading.current_thread()
        seen.append((worker is threading.main_thread(), worker.daemon, current_caller()))

    decide(tmp_path, open_test_store, record("set"), trust_run(Policy(reply)))
    assert seen == [(False, True, current_caller())]
    assert current_caller() is not None


def test_a_late_policy_cannot_change_what_is_written(
    tmp_path: Path, open_test_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tp, "COMPARE_TIME_LIMIT_SECONDS", 0.02)

    written = threading.Event()

    def reply(q: Any) -> None:
        # Changes its arguments only after athenaeum has stopped waiting.
        written.wait(30)
        _mutate(q)

    run = trust_run(Policy(reply), "shadow")
    incoming = {"type": "api", "ref": "new-ref"}
    decide(tmp_path, open_test_store, record("set", incoming), run, dry_run=False)
    assert run._late_call is not None
    written.set()
    run._late_call.join()
    assert incoming == {"type": "api", "ref": "new-ref"}
    meta = parse_frontmatter((tmp_path / "wiki" / "person-a.md").read_text())[0]
    assert meta["field_sources"]["job_title"] == incoming


# ---------------------------------------------------------------------------
# Active: the person who is asked
# ---------------------------------------------------------------------------


def test_incomparable_files_a_question_with_a_one_line_reason(tmp_path: Path, install: Any) -> None:
    reason = "first line\nsecond line " + "x" * 300
    install(Policy(answer("incomparable", reason)))
    write_page(tmp_path / "wiki")
    write_batch(tmp_path, record("set"))
    pending = librarian_phase(tmp_path, {**config_with(), **selected()})
    assert "field-correction" in pending
    [line] = [ln for ln in pending.splitlines() if ln.startswith("Reason: ")]
    cut = ("first line second line " + "x" * 300)[:200]
    assert line == f"Reason: trust policy: {cut}"


def test_the_escalation_cap_applies(tmp_path: Path, install: Any) -> None:
    install(Policy(answer("incomparable")))
    write_page(tmp_path / "wiki")
    write_batch(tmp_path, *[record("set", value=f"Title {n}") for n in range(5)])
    config = config_with(corrections={"max_escalations_per_run": 2})
    pending = librarian_phase(tmp_path, {**config, **selected()})
    assert pending.count("Correction ID:") == 2


def test_an_approved_removal_is_applied_without_asking_again(
    tmp_path: Path, install: Any, open_test_store: Any
) -> None:
    policy = Policy(answer("incomparable"))
    install(policy)
    page = write_page(tmp_path / "wiki")
    write_batch(tmp_path, record("remove"))
    config = {**config_with(), **selected()}
    pending = librarian_phase(tmp_path, config)
    assert len(policy.questions) == 1
    pending_path = tmp_path / "wiki" / "_pending_questions.md"
    pending_path.write_text(pending.replace("- [ ]", "- [x]", 1) + "\nratify\n")

    assert ingest_answers(pending_path, open_test_store(tmp_path), config=config) == 1

    assert parse_frontmatter(page.read_text())[0]["skills"] == []
    assert len(policy.questions) == 1


# ---------------------------------------------------------------------------
# The question
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op", ["set", "remove"])
def test_the_question(tmp_path: Path, open_test_store: Any, op: str) -> None:
    policy = Policy()
    decide(tmp_path, open_test_store, record(op), trust_run(policy), dry_run=False)
    [q] = policy.questions
    assert q == tp.SourceQuestion(
        incoming="claude:new-ref",
        existing="api:old-ref",
        entity_type="person",
        field=FIELDS[op],
        evidence_kind="unknown",
        operation=op,
        page_uid="person-a",
        reference=None,
        engine_outcome="defer",
        dry_run=False,
    )


def test_incoming_is_the_source_the_engine_ranks(
    tmp_path: Path, open_test_store: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(corrections, "_effective_incoming_source", lambda *a: "claude:demoted")
    policy = Policy()
    decide(tmp_path, open_test_store, record("set", "user:self"), trust_run(policy))
    assert [q.incoming for q in policy.questions] == ["claude:demoted"]


@pytest.mark.parametrize(
    ("observed_at", "edges", "outcome"),
    [
        ("2026-06-16", [], "defer"),
        ("2026-06-16", [{"over": "claude", "under": "api:old-ref"}], "apply"),
        (
            "2026-06-16",
            [
                {"over": "claude", "under": "api:old-ref"},
                {"over": "api:old-ref", "under": "claude"},
            ],
            "escalate",
        ),
    ],
)
def test_engine_outcome_includes_the_edges(
    tmp_path: Path, open_test_store: Any, observed_at: str, edges: list[Any], outcome: str
) -> None:
    policy = Policy()
    config = config_with(source_trust_enabled=True, source_trust_edges=edges)
    rec = record("set", observed_at=observed_at)
    decide(tmp_path, open_test_store, rec, trust_run(policy), config=config)
    assert [q.engine_outcome for q in policy.questions] == [outcome]


def test_reference_names_the_batch_and_position(
    tmp_path: Path, open_test_store: Any, install: Any
) -> None:
    policy = Policy()
    install(policy)
    write_page(tmp_path / "wiki")
    write_batch(tmp_path, record("set"), "not json", record("remove"))
    phase(tmp_path, open_test_store, {**config_with(), **selected()})
    assert [q.reference for q in policy.questions] == [
        correction_ref(BATCH_ID, 0),
        correction_ref(BATCH_ID, 2),
    ]


@pytest.mark.parametrize("dry_run", [True, False])
def test_dry_run_is_passed_on(
    tmp_path: Path, open_test_store: Any, install: Any, dry_run: bool
) -> None:
    policy = Policy()
    install(policy)
    write_page(tmp_path / "wiki")
    write_batch(tmp_path, record("set"))
    phase(tmp_path, open_test_store, {**config_with(), **selected()}, dry_run=dry_run)
    assert [q.dry_run for q in policy.questions] == [dry_run]


def test_the_dryrun_command_asks_with_dry_run(
    tmp_path: Path, open_test_store: Any, install: Any
) -> None:
    policy = Policy()
    factory_calls = install(policy)
    write_page(tmp_path / "wiki")
    write_batch(tmp_path, record("set"), record("remove"))
    run_trust_dryrun(store=open_test_store(tmp_path), config={**config_with(), **selected()})
    assert policy.questions and all(q.dry_run for q in policy.questions)
    assert len(factory_calls) == 1


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def test_the_policy_is_loaded_once_and_the_summary_counts(
    tmp_path: Path, open_test_store: Any, install: Any
) -> None:
    factory_calls = install(Policy(_raise))
    write_page(tmp_path / "wiki")
    write_batch(tmp_path, record("set"), record("remove"))
    write_batch(tmp_path, record("set", value="Other"), name="20260807T030000Z-2b3c4d5e")
    summary = phase(tmp_path, open_test_store, {**config_with(), **selected("shadow")})
    assert len(factory_calls) == 1
    assert summary["trust_policy"] == {"asked": 3, "failed": 3, "late": 0}


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize(
    "section",
    [{"provider": "test-policy"}, {"provider": "test-policy", "mode": "shadow"}, {"provider": 7}],
)
def test_a_shadow_load_refusal_warns_once_and_uses_athenaeums_rules(
    tmp_path: Path,
    open_test_store: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    section: dict[str, Any],
) -> None:
    monkeypatch.setattr(tp, "_entry_points", lambda: [])
    write_page(tmp_path / "wiki")
    write_batch(tmp_path, record("set", "user:self"), record("remove", "user:self"))
    with caplog.at_level(logging.WARNING, logger="athenaeum.trust_policy"):
        summary = phase(tmp_path, open_test_store, {**config_with(), "trust_policy": section})
    assert len([r for r in caplog.records if r.name == "athenaeum.trust_policy"]) == 1
    assert summary["dispositions"] == {"applied": 2}
    assert "trust_policy" not in summary


@pytest.mark.parametrize(
    "section",
    [
        {"provider": "test-policy", "mode": "active"},
        {"provider": "test-policy", "mode": "loud"},
        {"provider": "test-policy", "mode": None},
        "test-policy",
        ["test-policy"],
    ],
)
def test_any_other_load_refusal_stops_before_any_write(
    tmp_path: Path, open_test_store: Any, monkeypatch: pytest.MonkeyPatch, section: Any
) -> None:
    monkeypatch.setattr(tp, "_entry_points", lambda: [])
    write_page(tmp_path / "wiki")
    write_batch(tmp_path, record("set", "user:self"))
    before = _files(tmp_path)
    with pytest.raises(tp.TrustPolicyLoadError):
        phase(tmp_path, open_test_store, {**config_with(), "trust_policy": section})
    assert _files(tmp_path) == before
