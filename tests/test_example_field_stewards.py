# SPDX-License-Identifier: Apache-2.0
"""The example trust policy ``examples/field-stewards`` (athenaeum#4178)."""

from __future__ import annotations

import ast
import dataclasses
import datetime
import importlib.metadata
import importlib.util
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tomllib
import venv
from collections.abc import Callable, Sequence
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
import yaml

from athenaeum import trust_policy as tp
from athenaeum.cli import main as athenaeum_main
from athenaeum.corrections import correction_ref, process_batch_file
from athenaeum.trust_policy_conformance import TrustPolicyConformanceTests
from tests.environ_support import child_environ
from tests.reader_support import reader_over
from tests.store_support import wiki_index
from tests.test_corrections_trust_policy import (
    BATCH_ID,
    config_with,
    librarian_phase,
    record,
    write_batch,
    write_page,
)

EXAMPLE = Path(__file__).resolve().parent.parent / "examples" / "field-stewards"
PACKAGE = EXAMPLE / "field_stewards"


def _load_package() -> ModuleType:
    """Import the example by path (it lives outside the package)."""
    spec = importlib.util.spec_from_file_location(
        "field_stewards", PACKAGE / "__init__.py", submodule_search_locations=[str(PACKAGE)]
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["field_stewards"] = module  # dataclasses looks its module up
    spec.loader.exec_module(module)
    return module


field_stewards = _load_package()

HR = "api:hr-system"
#: The table of the issue and the README, with a row for any page type.
TABLE: list[dict[str, Any]] = [
    {
        "field": "payment_details",
        "entity_type": "company",
        "source": "api:finance-db",
        "person": "person:dana",
    },
    {
        "field": "payment_details",
        "entity_type": "company",
        "source": "api:billing",
        "person": "person:lee",
        "since": datetime.date(2027, 1, 1),
    },
    {"field": "job_title", "entity_type": "person", "source": HR, "person": "person:sam"},
    {"field": "website", "source": "api:web-team"},
]


def make(table: Any = TABLE, today: str = "2026-12-01", log: Path | None = None) -> Any:
    options = {"stewards": table} if log is None else {"stewards": table, "log": str(log)}
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(field_stewards, "_today", lambda: datetime.date.fromisoformat(today))
        return field_stewards.factory(options)


def question(incoming: Any = HR, existing: Any = "api:crm", **extra: Any) -> tp.SourceQuestion:
    asked: dict[str, Any] = {
        "incoming": incoming,
        "existing": existing,
        "entity_type": "person",
        "field": "job_title",
        "evidence_kind": "unknown",
        "operation": "set",
        "page_uid": "person-a",
        "reference": correction_ref("batch-1", 0),
        "engine_outcome": "escalate",
        "dry_run": False,
    }
    return tp.SourceQuestion(**{**asked, **extra})


def rows_of(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


# ---------------------------------------------------------------------------
# The package
# ---------------------------------------------------------------------------


def test_pyproject() -> None:
    project = tomllib.loads((EXAMPLE / "pyproject.toml").read_text(encoding="utf-8"))
    assert project["project"]["name"] == "athenaeum-example-field-stewards"
    assert project["build-system"]["build-backend"] == "hatchling.build"
    assert project["project"]["dependencies"] == []
    assert project["project"]["entry-points"] == {
        tp.ENTRY_POINT_GROUP: {"field-stewards": "field_stewards:factory"}
    }


def test_it_imports_only_the_standard_library() -> None:
    sources = sorted(PACKAGE.glob("**/*.py"))
    assert {path.name for path in sources} >= {"__init__.py", "__main__.py"}
    imported: set[str] = set()
    for path in sources:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported |= {alias.name.partition(".")[0] for alias in node.names}
            elif isinstance(node, ast.ImportFrom):
                assert node.level == 0 and node.module
                imported.add(node.module.partition(".")[0])
    assert imported and imported <= sys.stdlib_module_names


GOOD = {"field": "job_title", "source": HR}


@pytest.mark.parametrize(
    "bad",
    [
        {"source": HR},
        {"field": "job_title"},
        {**GOOD, "field": " "},
        {**GOOD, "source": "hr-system"},
        {**GOOD, "source": "api:"},
        {**GOOD, "source": ":hr-system"},
        {**GOOD, "source": {"type": "api", "ref": "hr-system"}},
        {**GOOD, "since": "soon"},
        {**GOOD, "since": 2027},
        {**GOOD, "since": datetime.datetime(2027, 1, 1, 9, 30)},
        {**GOOD, "sinse": datetime.date(2027, 1, 1)},
        {"field": "website", "source": "api:other"},
        "job_title",
    ],
)
def test_a_row_it_cannot_use_is_named(bad: Any) -> None:
    with pytest.raises(ValueError, match=r"\brow 2\b"):
        make([{"field": "website", "source": "api:web-team"}, bad])


@pytest.mark.parametrize("table", [None, [], {"field": "job_title"}])
def test_no_table_is_refused(table: Any) -> None:
    with pytest.raises(ValueError, match="stewards must be a list"):
        make(table)


@pytest.mark.parametrize("log", ["", 7])
def test_a_log_that_is_not_a_path_is_refused(log: Any) -> None:
    with pytest.raises(ValueError, match="options.log"):
        field_stewards.factory({"stewards": TABLE, "log": log})


def test_the_tables_in_the_readme_load() -> None:
    text = (EXAMPLE / "README.md").read_text(encoding="utf-8")
    table, section = [yaml.safe_load(b) for b in re.findall(r"```yaml\n(.*?)```", text, re.S)]
    assert field_stewards.factory(table).compare(question()).relation == "outranks"
    assert section["trust_policy"]["provider"] == "field-stewards"
    assert field_stewards.factory(section["trust_policy"]["options"])


# ---------------------------------------------------------------------------
# What it answers
# ---------------------------------------------------------------------------

STEWARD = f"field steward: {HR} is the steward of job_title"
NEITHER = "field steward: neither source is the steward of job_title"
HR_MAPPING = {"type": "api", "ref": "hr-system"}


@pytest.mark.parametrize("operation", ["set", "remove"])
@pytest.mark.parametrize(
    ("incoming", "existing", "extra", "expected"),
    [
        (HR, "api:crm", {}, ("outranks", STEWARD)),
        (HR_MAPPING, {"type": "api", "ref": "crm"}, {}, ("outranks", STEWARD)),
        (HR, None, {}, ("outranks", STEWARD)),
        ("api:crm", HR, {}, ("outranked", STEWARD)),
        ("api:crm", HR_MAPPING, {}, ("outranked", STEWARD)),
        ("api:crm", "user:owner", {}, ("incomparable", NEITHER)),
        ("api:hr-system-2", None, {}, ("incomparable", NEITHER)),  # the match is exact
        (HR, HR_MAPPING, {}, None),
        (HR, "api:crm", {"field": "nickname"}, None),
        (HR, "api:crm", {"entity_type": "company"}, None),
        (HR, "api:crm", {"entity_type": None}, None),
    ],
)
def test_compare(
    operation: str, incoming: Any, existing: Any, extra: Any, expected: tuple[str, str] | None
) -> None:
    answer = make().compare(question(incoming, existing, operation=operation, **extra))
    assert (answer and (answer.relation, answer.reason)) == expected


@pytest.mark.parametrize("entity_type", ["person", None])
def test_a_row_with_no_page_type_is_for_any(entity_type: str | None) -> None:
    asked = question("api:web-team", field="website", entity_type=entity_type)
    assert make().compare(asked).relation == "outranks"


def test_a_row_for_the_page_type_comes_before_one_for_any() -> None:
    policy = make([{**GOOD, "source": "api:any"}, {**GOOD, "entity_type": "person"}])
    assert policy.compare(question(HR, "api:any")).relation == "outranks"
    assert policy.compare(question(HR, "api:any", entity_type="team")).relation == "outranked"


@pytest.mark.parametrize("table", [TABLE, [*reversed(TABLE)]], ids=["in-order", "reversed"])
@pytest.mark.parametrize(
    ("today", "steward"),
    [
        ("2026-12-31", "api:finance-db"),
        ("2027-01-01", "api:billing"),
        ("2027-06-01", "api:billing"),
    ],
)
def test_handover(table: Any, today: str, steward: str) -> None:
    asked = question(
        "api:billing", "api:finance-db", field="payment_details", entity_type="company"
    )
    answer = make(table, today).compare(asked)
    assert answer.relation == ("outranks" if steward == "api:billing" else "outranked")
    assert answer.reason == f"field steward: {steward} is the steward of payment_details"


def test_a_field_whose_first_steward_is_still_to_come_has_none() -> None:
    table = [{**GOOD, "since": "2027-01-01"}]
    assert make(table, "2026-12-31").compare(question()) is None
    assert make(table, "2027-01-01").compare(question()).relation == "outranks"


def test_the_date_is_read_once(monkeypatch: pytest.MonkeyPatch) -> None:
    days = iter([datetime.date(2026, 12, 31)])
    monkeypatch.setattr(field_stewards, "_today", lambda: next(days))
    policy = field_stewards.factory({"stewards": TABLE})
    asked = question("api:billing", field="payment_details", entity_type="company")
    # A second reading of the date would raise StopIteration.
    assert [policy.compare(asked).relation for _ in range(3)] == ["incomparable"] * 3


@pytest.mark.parametrize(("incoming", "existing"), [(HR, None), ("a:b", HR), ("a:b", "c:d")])
def test_a_reason_is_one_short_line(incoming: str, existing: str | None) -> None:
    field = "f\n" + "x" * 298
    policy = make([{"field": field, "source": HR}])
    reason = policy.compare(question(incoming, existing, field=field)).reason
    assert len(reason) == 200 and reason.splitlines() == [reason]


class TestConformance(TrustPolicyConformanceTests):
    def make_policy(self) -> Any:
        return make()

    def source_questions(self) -> Sequence[tp.SourceQuestion]:
        questions = super().source_questions()
        inside = [dataclasses.replace(q, incoming=HR, entity_type="person") for q in questions]
        outside = [dataclasses.replace(q, field="nickname") for q in questions]
        policy = self.make_policy()
        assert any(policy.compare(q) for q in inside)
        assert not any(policy.compare(q) for q in outside)
        return [*questions, *inside, *outside]


def _notes(policy: Any, **hit: Any) -> list[str]:
    given = {"page_uid": "p", "entity_type": "company", "source": None, "updated": None, **hit}
    answer = policy.recall_notes(tp.RecallQuestion(hits=(tp.RecallHit(**given),), deadline=0.0))
    assert set(answer) <= {"p"}
    assert all(note.label == "Steward" for note in answer.get("p", []))
    return [note.value for note in answer.get("p", [])]


def test_recall_notes() -> None:
    policy = make(today="2027-02-01")
    plain = "payment_details: api:billing"
    older = " (since 2027-01-01; page is older)"
    assert _notes(policy) == [plain]  # and none for the row that names no page type
    assert _notes(policy, source="api:billing") == [f"{plain} (page source)"]
    assert _notes(policy, updated="2026-12-31") == [plain + older]
    assert _notes(policy, updated="2026-12-31T23:59:00Z") == [plain + older]
    assert _notes(policy, updated="2027-01-01") == [plain]
    assert _notes(policy, updated="last week") == [plain]
    assert _notes(policy, source={"type": "api", "ref": "billing"}, updated="2026-12-31") == [
        f"{plain} (page source){older}"
    ]
    assert _notes(policy, entity_type="event") == _notes(policy, entity_type=None) == []


def test_recall_notes_keep_the_limits() -> None:
    policy = make([{**GOOD, "field": f"f{n}", "entity_type": "company"} for n in range(6)])
    assert _notes(policy) == [f"f{n}: {HR}" for n in range(4)]
    long = {"field": "x" * 50, "entity_type": "company", "source": HR, "since": "2026-06-01"}
    # 65 characters: a suffix of 14 fits, and the one about the date does not.
    assert _notes(make([long]), source=HR, updated="2026-01-01") == [
        f"{'x' * 50}: {HR} (page source)"
    ]
    assert _notes(make([{**long, "field": "x" * 300}]), source=HR) == ["x" * 80]


def test_suggest_answerers() -> None:
    policy = make([*TABLE, {"field": "team", "source": HR, "person": "person:sam"}])

    def ask(item_type: str, *candidates: str) -> Any:
        return policy.suggest_answerers(
            tp.AnswererQuestion("item-1", item_type, "store-1", ("p",), candidates)
        )

    everyone = ("person:ada", "person:sam", "person:lee", "person:dana")
    assert ask("question", *everyone) == ["person:dana", "person:lee", "person:sam"]
    assert ask("question", "person:sam") == ["person:sam"]
    assert not ask("question", "person:ada")
    assert ask("merge", *everyone) is None


# ---------------------------------------------------------------------------
# The difference log
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("incoming", "existing", "relation", "same"),
    [
        (HR, "api:crm", "outranks", "apply"),
        ("api:crm", HR, "outranked", "defer"),
        ("api:crm", "user:owner", "incomparable", "escalate"),
    ],
)
def test_a_row_is_written_only_where_the_decision_would_change(
    tmp_path: Path, incoming: str, existing: str, relation: str, same: str
) -> None:
    log = tmp_path / "log.jsonl"
    policy = make(log=log)
    for outcome in ("apply", "defer", "escalate"):
        policy.compare(question(incoming, existing, engine_outcome=outcome))
        policy.compare(question(incoming, existing, engine_outcome=outcome, dry_run=True))
        policy.compare(question(incoming, existing, engine_outcome=outcome, field="nickname"))
    rows = rows_of(log)
    assert [r["engine_outcome"] for r in rows] == [
        o for o in ("apply", "defer", "escalate") if o != same
    ]
    expected = dataclasses.asdict(question(incoming, existing, engine_outcome="x"))
    del expected["dry_run"]
    for row in rows:
        assert row == {
            **expected,
            "engine_outcome": row["engine_outcome"],
            "relation": relation,
        }


def test_a_source_mapping_is_logged_by_its_name(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    make(log=log).compare(question({**HR_MAPPING, "note": "the value was Director"}, None))
    assert rows_of(log)[0]["incoming"] == HR
    assert "Director" not in log.read_text(encoding="utf-8")


def test_a_log_that_cannot_be_written_is_reported_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    policy, plain = make(log=tmp_path / "absent" / "log.jsonl"), make()
    with caplog.at_level(logging.WARNING):
        for asked in (question(), question("api:crm", HR), question("api:crm", None)):
            asked = dataclasses.replace(asked, engine_outcome="other")
            assert policy.compare(asked) == plain.compare(asked) is not None
    assert len(caplog.records) == 1
    assert not (tmp_path / "absent").exists()


def _log_line(reference: str | None, outcome: str, relation: str, field: str = "job_title") -> str:
    asked = dataclasses.asdict(question(reference=reference, engine_outcome=outcome, field=field))
    del asked["dry_run"]
    return json.dumps({**asked, "relation": relation}) + "\n"


SUMMARY = """\
Records where field stewards would have changed the decision: 6

job_title: 5
  athenaeum: apply, field stewards: incomparable: 1
  athenaeum: apply, field stewards: outranked: 1
  athenaeum: defer, field stewards: outranks: 3

payment_details: 1
  athenaeum: escalate, field stewards: outranks: 1

Rows with no reference, counted one each: 2
Lines that could not be read, not counted: 2
"""


def _summary(*args: str) -> subprocess.CompletedProcess[str]:
    env = child_environ({**os.environ, "PYTHONPATH": str(EXAMPLE), "PYTHONDONTWRITEBYTECODE": "1"})
    return subprocess.run(
        [sys.executable, "-m", "field_stewards", *args],
        capture_output=True,
        text=True,
        env=child_environ(env),
    )


def test_the_summary(tmp_path: Path) -> None:
    log = tmp_path / "log.jsonl"
    log.write_text(
        _log_line("b#0", "apply", "outranked")
        + _log_line("b#1", "defer", "outranks")
        + _log_line("b#0", "apply", "incomparable")  # b#0 again: this row counts
        + _log_line("b#2", "apply", "outranked")
        + _log_line("b#3", "escalate", "outranks", "payment_details")
        + _log_line(None, "defer", "outranks") * 2
        + '\n{"reference": "b#4", "fie\n[]\n',
        encoding="utf-8",
    )
    result = _summary(str(log))
    assert (result.returncode, result.stdout, result.stderr) == (0, SUMMARY, "")


def test_the_summary_of_nothing(tmp_path: Path) -> None:
    (tmp_path / "empty").touch()
    assert _summary(str(tmp_path / "empty")).stdout.splitlines()[0].endswith(": 0")
    assert _summary(str(tmp_path / "absent")).returncode == 1
    assert _summary().returncode == 2


# ---------------------------------------------------------------------------
# Through the engine
# ---------------------------------------------------------------------------

#: By athenaeum's own rules an ``api:`` source outranks a ``claude:`` one, so here the
#: steward is the weaker source.
STEWARDED = "claude:hr-notes"
OLD_TITLE, NEW_TITLE = "Old title", "New title"


@pytest.fixture
def installed(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The example as an installed package; returns the policies its factory built."""
    built: list[Any] = []

    def factory(options: Any) -> Any:
        built.append(field_stewards.factory(options))
        return built[-1]

    entry = SimpleNamespace(
        name="field-stewards", value="field_stewards:factory", load=lambda: factory
    )
    monkeypatch.setattr(
        importlib.metadata,
        "entry_points",
        lambda **kw: [entry] if kw.get("group") == tp.ENTRY_POINT_GROUP else [],
    )
    return built


def _config(mode: str, log: Path | None = None) -> dict[str, Any]:
    options: dict[str, Any] = {
        "stewards": [{"field": "job_title", "entity_type": "person", "source": STEWARDED}]
    }
    if log is not None:
        options["log"] = str(log)
    section = {"provider": "field-stewards", "mode": mode, "options": options}
    return {**config_with(), "trust_policy": section}


#: Page, source of the value on it, correction, and the built-in disposition.
CASES: dict[str, tuple[str | None, dict[str, Any], str]] = {
    "steward-meets-stronger": ("api:crm", record("set", STEWARDED), "deferred-lower-precedence"),
    "two-others": ("claude:notes", record("set", "api:crm"), "applied"),
    "outside-the-table": ("claude:notes", record("remove", "api:crm"), "applied"),
    "first-value": (None, record("set", "api:crm"), "applied"),
    "steward-meets-weaker": ("model-prior:guess", record("set", STEWARDED), "applied"),
}


def _write_store(root: Path) -> Path:
    records = []
    for uid, (existing, correction, _builtin) in CASES.items():
        page = write_page(root / "wiki", existing, uid=uid)
        if existing is None:
            text = page.read_text(encoding="utf-8")
            page.write_text(re.sub(r"(?m)^ *job_title: .*\n", "", text), encoding="utf-8")
        records.append({**correction, "target": {"uid": uid}})
    return write_batch(root, *records)


def _run_batch(root: Path, open_store: Any, run: tp.TrustPolicyRun | None) -> list[tuple[str, str]]:
    batch = _write_store(root)
    outcome = process_batch_file(
        batch,
        json.loads(batch.read_text(encoding="utf-8").splitlines()[0]),
        "feed",
        index=wiki_index(root / "wiki", reader=reader_over(root)),
        store=open_store(root),
        config=config_with(),
        trust_run=run,
    )
    return [(result.disposition, result.reason) for result in outcome.results]


def test_the_loader_returns_the_example(installed: list[Any]) -> None:
    loaded = tp.load_trust_policy(_config("shadow"))
    assert loaded is not None and loaded.policy is installed[0]
    assert (loaded.name, loaded.mode) == ("field-stewards", "shadow")
    assert loaded.methods == set(tp.POLICY_METHODS)


def test_shadow_changes_no_decision_and_logs_the_differences(
    tmp_path: Path, open_test_store: Any, installed: list[Any]
) -> None:
    log = tmp_path / "log.jsonl"
    builtin = _run_batch(tmp_path / "builtin", open_test_store, None)
    assert [disposition for disposition, _ in builtin] == [case[2] for case in CASES.values()]
    run = tp.load_trust_policy_run(_config("shadow", log))
    assert _run_batch(tmp_path / "shadow", open_test_store, run) == builtin

    rows = rows_of(log)
    assert [(r["page_uid"], r["reference"], r["engine_outcome"], r["relation"]) for r in rows] == [
        ("steward-meets-stronger", correction_ref(BATCH_ID, 0), "defer", "outranks"),
        ("two-others", correction_ref(BATCH_ID, 1), "apply", "incomparable"),
    ]
    text = log.read_text(encoding="utf-8")
    assert OLD_TITLE not in text and NEW_TITLE not in text and "old-skill" not in text


def test_without_the_option_no_log_is_written(
    tmp_path: Path, open_test_store: Any, installed: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    _run_batch(tmp_path / "builtin", open_test_store, None)
    _run_batch(tmp_path / "shadow", open_test_store, tp.load_trust_policy_run(_config("shadow")))
    assert list(work.iterdir()) == []
    builtin, shadow = (
        {path.relative_to(tmp_path / name) for path in (tmp_path / name).rglob("*")}
        for name in ("builtin", "shadow")
    )
    assert shadow == builtin


def test_active(
    tmp_path: Path,
    open_test_store: Any,
    installed: list[Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[str] = []
    compare: Callable[..., Any] = field_stewards.FieldStewards.compare

    def recording(self: Any, q: Any) -> Any:
        asked.append(q.page_uid)
        return compare(self, q)

    monkeypatch.setattr(field_stewards.FieldStewards, "compare", recording)
    builtin = dict(zip(CASES, _run_batch(tmp_path / "builtin", open_test_store, None)))
    run = tp.load_trust_policy_run(_config("active"))
    active = dict(zip(CASES, _run_batch(tmp_path / "active", open_test_store, run)))

    steward = f"trust policy: field steward: {STEWARDED} is the steward of job_title"
    neither = "trust policy: field steward: neither source is the steward of job_title"
    assert active["steward-meets-stronger"] == ("applied", steward)
    assert active["two-others"] == ("escalated", neither)
    assert active["outside-the-table"] == builtin["outside-the-table"]
    assert active["first-value"] == builtin["first-value"]
    assert active["first-value"][0] == "applied"
    assert "first-value" not in asked and "outside-the-table" in asked


def test_active_asks_a_person_with_the_examples_reason(
    tmp_path: Path, installed: list[Any]
) -> None:
    _write_store(tmp_path)
    pending = librarian_phase(tmp_path, _config("active"))
    reasons = [line for line in pending.splitlines() if line.startswith("Reason: ")]
    assert reasons == [
        "Reason: trust policy: field steward: neither source is the steward of job_title"
    ]


def test_the_dryrun_command_adds_no_row(
    tmp_path: Path, installed: list[Any], capsys: pytest.CaptureFixture[str]
) -> None:
    root, log = tmp_path / "store", tmp_path / "log.jsonl"
    _write_store(root)
    log.write_text("kept\n", encoding="utf-8")
    config = _config("shadow", log)
    (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    seen: list[bool] = []
    with pytest.MonkeyPatch.context() as patch:
        compare: Callable[..., Any] = field_stewards.FieldStewards.compare
        patch.setattr(
            field_stewards.FieldStewards,
            "compare",
            lambda self, q: seen.append(q.dry_run) or compare(self, q),
        )
        assert athenaeum_main(["corrections-trust-dryrun", "--path", str(root), "--json"]) == 0
    assert seen and all(seen)
    assert log.read_text(encoding="utf-8") == "kept\n"


# ---------------------------------------------------------------------------
# Installing it
# ---------------------------------------------------------------------------

_USE_INSTALLED = """
import importlib.metadata
[entry] = [e for e in importlib.metadata.entry_points(group="athenaeum.trust_policies")
           if e.name == "field-stewards"]
policy = entry.load()({"stewards": [{"field": "job_title", "source": "api:hr-system"}]})
print(policy.interface_version)
"""


def test_the_wheel_installs_and_declares_the_policy(tmp_path: Path) -> None:
    pytest.importorskip("build", reason="`build` not installed; `pip install athenaeum[dev]`")
    source = tmp_path / "source"
    shutil.copytree(EXAMPLE, source, ignore=shutil.ignore_patterns("__pycache__"))
    env = child_environ(
        {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "PIP_"))}
    )

    def run(*command: str) -> str:
        done = subprocess.run(
            command, capture_output=True, text=True, env=child_environ(env), cwd=tmp_path
        )
        assert done.returncode == 0, f"{command}\n{done.stdout}\n{done.stderr}"
        return done.stdout

    out = str(tmp_path / "dist")
    run(sys.executable, "-m", "build", "--wheel", "--no-isolation", "--outdir", out, str(source))
    [wheel] = Path(out).glob("*.whl")
    venv.create(tmp_path / "venv", with_pip=True)
    [python] = [
        p
        for p in (tmp_path / "venv/bin/python", tmp_path / "venv/Scripts/python.exe")
        if p.exists()
    ]
    run(str(python), "-m", "pip", "install", "--no-deps", "--no-index", str(wheel))
    assert run(str(python), "-c", _USE_INSTALLED).strip() == "1"
