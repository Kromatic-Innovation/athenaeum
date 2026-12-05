# SPDX-License-Identifier: Apache-2.0
"""Tests for the LinkedIn and Slack export example adapters (athenaeum#3322).

Runs ``examples/adapters/linkedin_export.py`` and ``examples/adapters/slack_export.py``
as a user would (a subprocess on a hand-written fixture export), then checks the
output against the adapter contract: ``athenaeum intake check`` accepts it, a
re-run duplicates nothing, a malformed export fails before anything is written,
stdout carries counts only, and a compile run turns the output into pages.
"""

from __future__ import annotations

import ast
import csv
import io
import json
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main as athenaeum_main
from tests.conftest import FakeLLMClient

_REPO = Path(__file__).resolve().parent.parent
_EXAMPLES = _REPO / "examples" / "adapters"
_FIXTURES = _REPO / "tests" / "fixtures" / "example_exports"
LINKEDIN = _EXAMPLES / "linkedin_export.py"
SLACK = _EXAMPLES / "slack_export.py"
LINKEDIN_EXPORT = _FIXTURES / "linkedin"
SLACK_EXPORT = _FIXTURES / "slack"

# Values that appear in the fixtures and must never reach standard output.
_PRIVATE_LINKEDIN = [
    "Ada",
    "Fixturewright",
    "Boris",
    "Testmann",
    "Zephyr Gauges",
    "Quillon",
    "linkedin.com/in/",
    "fixture-widgets.example",
    "brass flange",
    "pallet routing",
]
_PRIVATE_SLACK = ["Dana", "Eli Sample", "glaze trial", "Kiln three", "slip clay", "cone 6"]

CASES = [
    pytest.param(LINKEDIN, LINKEDIN_EXPORT, ["--messages"], "linkedin", id="linkedin"),
    pytest.param(
        SLACK, SLACK_EXPORT, ["--channel", "general", "--channel", "kiln-ops"], "slack", id="slack"
    ),
]


def _run(script: Path, *args: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *map(str, args)],
        capture_output=True,
        text=True,
        check=False,
    )


def _kb(tmp_path: Path) -> Path:
    kb = tmp_path / "kb"
    (kb / "raw").mkdir(parents=True)
    return kb


def _records(kb: Path, source: str) -> list[Path]:
    return sorted((kb / "raw" / source).glob("*.md")) if (kb / "raw" / source).exists() else []


def _all_files(root: Path) -> list[Path]:
    return sorted(p for p in root.rglob("*") if p.is_file())


def _zip_of(directory: Path, target: Path, *, wrap: str = "") -> Path:
    with zipfile.ZipFile(target, "w") as zf:
        for path in sorted(directory.rglob("*")):
            if path.is_file():
                arc = path.relative_to(directory).as_posix()
                zf.write(path, f"{wrap}/{arc}" if wrap else arc)
    return target


def _sources(files: list[Path]) -> list[str]:
    out = []
    for f in files:
        m = re.search(r'^source: "(.*)"$', f.read_text(encoding="utf-8"), re.MULTILINE)
        assert m, f
        out.append(m.group(1))
    return out


# --- AC1: no engine import ----------------------------------------------------


@pytest.mark.parametrize("script", [LINKEDIN, SLACK], ids=["linkedin", "slack"])
def test_example_imports_nothing_from_athenaeum(script: Path) -> None:
    tree = ast.parse(script.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
    assert [m for m in imported if m.split(".")[0] == "athenaeum"] == []


@pytest.mark.parametrize("script", [LINKEDIN, SLACK], ids=["linkedin", "slack"])
def test_docstring_states_the_date_the_vendor_format_was_checked(script: Path) -> None:
    doc = ast.get_docstring(ast.parse(script.read_text(encoding="utf-8"))) or ""
    assert "Vendor format checked: 2026-12-05" in doc


# --- AC2: intake check accepts the output ---------------------------------------


@pytest.mark.parametrize(("script", "export", "extra", "source"), CASES)
def test_output_passes_intake_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    script: Path,
    export: Path,
    extra: list[str],
    source: str,
) -> None:
    kb = _kb(tmp_path)
    proc = _run(script, export, kb, *extra)
    assert proc.returncode == 0, proc.stderr
    assert _records(kb, source)
    capsys.readouterr()
    rc = athenaeum_main(["intake", "check", "--path", str(kb), str(kb / "raw" / source)])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "0 error(s), 0 warning(s)" in out


# --- AC3: re-running duplicates nothing -----------------------------------------


@pytest.mark.parametrize(("script", "export", "extra", "source"), CASES)
def test_second_run_writes_nothing_new(
    tmp_path: Path, script: Path, export: Path, extra: list[str], source: str
) -> None:
    kb = _kb(tmp_path)
    assert _run(script, export, kb, *extra).returncode == 0
    first = _records(kb, source)
    first_text = {p.name: p.read_text(encoding="utf-8") for p in first}
    again = _run(script, export, kb, *extra)
    assert again.returncode == 0
    assert "written=0" in again.stdout
    second = _records(kb, source)
    assert {p.name: p.read_text(encoding="utf-8") for p in second} == first_text
    handles = _sources(second)
    assert len(handles) == len(set(handles)), "a record handle appears in two files"


def test_changed_slack_month_is_written_as_a_new_file(tmp_path: Path) -> None:
    export = tmp_path / "export"
    shutil.copytree(SLACK_EXPORT, export)
    kb = _kb(tmp_path)
    args = ["--channel", "kiln-ops"]
    assert _run(SLACK, export, kb, *args).returncode == 0
    day = export / "kiln-ops" / "2026-01-12.json"
    messages = json.loads(day.read_text(encoding="utf-8"))
    messages.append(
        {"type": "message", "user": "U002", "text": "A later note.", "ts": "1768215600.0"}
    )
    day.write_text(json.dumps(messages), encoding="utf-8")
    proc = _run(SLACK, export, kb, *args)
    assert "written=1" in proc.stdout
    assert len(_records(kb, "slack")) == 2


# --- AC4: a malformed export fails loudly, writing nothing ------------------------


def _drop_csv_column(path: Path, column: str) -> None:
    """Rewrite a CSV (after any notes before its header) without *column*."""
    lines = path.read_text(encoding="utf-8").splitlines()
    header_at = next(i for i, line in enumerate(lines) if column in line.split(","))
    rows = list(csv.reader(io.StringIO("\n".join(lines[header_at:]) + "\n")))
    cut = rows[0].index(column)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    for row in rows:
        writer.writerow(row[:cut] + row[cut + 1 :])
    path.write_text("\n".join(lines[:header_at]) + "\n" + out.getvalue(), encoding="utf-8")


def test_linkedin_missing_column_names_it_and_writes_nothing(tmp_path: Path) -> None:
    export = tmp_path / "export"
    shutil.copytree(LINKEDIN_EXPORT, export)
    _drop_csv_column(export / "Connections.csv", "Company")
    kb = _kb(tmp_path)
    proc = _run(LINKEDIN, export, kb, "--messages")
    assert proc.returncode != 0
    assert "Company" in proc.stderr
    assert _all_files(kb) == []


def test_linkedin_missing_messages_column_names_it_and_writes_nothing(tmp_path: Path) -> None:
    export = tmp_path / "export"
    shutil.copytree(LINKEDIN_EXPORT, export)
    _drop_csv_column(export / "messages.csv", "CONVERSATION ID")
    kb = _kb(tmp_path)
    proc = _run(LINKEDIN, export, kb, "--messages")
    assert proc.returncode != 0
    assert "CONVERSATION ID" in proc.stderr
    assert _all_files(kb) == []


def test_slack_missing_key_names_it_and_writes_nothing(tmp_path: Path) -> None:
    export = tmp_path / "export"
    shutil.copytree(SLACK_EXPORT, export)
    channels = json.loads((export / "channels.json").read_text(encoding="utf-8"))
    for channel in channels:
        del channel["id"]
    (export / "channels.json").write_text(json.dumps(channels), encoding="utf-8")
    kb = _kb(tmp_path)
    proc = _run(SLACK, export, kb, "--channel", "general")
    assert proc.returncode != 0
    assert "id" in proc.stderr and "channels.json" in proc.stderr
    assert _all_files(kb) == []


def test_slack_bad_message_in_a_later_channel_writes_nothing(tmp_path: Path) -> None:
    """Validation covers every selected channel before the first file is written."""
    export = tmp_path / "export"
    shutil.copytree(SLACK_EXPORT, export)
    day = export / "kiln-ops" / "2026-01-12.json"
    day.write_text(json.dumps([{"type": "message", "user": "U001", "text": "x"}]), encoding="utf-8")
    kb = _kb(tmp_path)
    proc = _run(SLACK, export, kb, "--channel", "general", "--channel", "kiln-ops")
    assert proc.returncode != 0
    assert "ts" in proc.stderr
    assert _all_files(kb) == []


@pytest.mark.parametrize("bad_ts", ["not-a-number", None, "nan", "inf", "1e300"])
def test_slack_invalid_ts_names_it_and_writes_nothing(tmp_path: Path, bad_ts: object) -> None:
    """A malformed ``ts`` is a clean export error, not a traceback."""
    export = tmp_path / "export"
    shutil.copytree(SLACK_EXPORT, export)
    day = export / "kiln-ops" / "2026-01-12.json"
    day.write_text(
        json.dumps([{"type": "message", "user": "U001", "text": "x", "ts": bad_ts}]),
        encoding="utf-8",
    )
    kb = _kb(tmp_path)
    proc = _run(SLACK, export, kb, "--channel", "general", "--channel", "kiln-ops")
    assert proc.returncode != 0
    assert "Traceback" not in proc.stderr
    assert "'ts'" in proc.stderr
    assert _all_files(kb) == []


# --- AC5: stdout carries counts only ----------------------------------------------


@pytest.mark.parametrize(
    ("script", "export", "extra", "private"),
    [
        pytest.param(LINKEDIN, LINKEDIN_EXPORT, ["--messages"], _PRIVATE_LINKEDIN, id="linkedin"),
        pytest.param(
            SLACK,
            SLACK_EXPORT,
            ["--channel", "general", "--channel", "kiln-ops"],
            _PRIVATE_SLACK,
            id="slack",
        ),
    ],
)
def test_stdout_has_no_names_or_message_text(
    tmp_path: Path, script: Path, export: Path, extra: list[str], private: list[str]
) -> None:
    for flags in (extra, [*extra, "--dry-run"]):
        proc = _run(script, export, _kb(tmp_path / ("a" if "--dry-run" in flags else "b")), *flags)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip()
        for value in private:
            assert value not in proc.stdout + proc.stderr


def test_slack_listing_has_no_names_or_message_text(tmp_path: Path) -> None:
    proc = _run(SLACK, SLACK_EXPORT, _kb(tmp_path))
    assert proc.returncode == 0
    for value in _PRIVATE_SLACK:
        assert value not in proc.stdout


# --- AC6: a compile run produces pages ------------------------------------------


def _compile_responder(**params: Any) -> str:
    """Canned model: one `create` action per raw file, named from its heading."""
    content = params["messages"][0]["content"]
    if "## Entity to create" in content:
        name = re.search(r"^Name: (.+)$", content, re.MULTILINE).group(1)  # type: ignore[union-attr]
        return f"# {name}\n\nCompiled from an export.\n\n[^1]: export"
    if "## Existing page content" in content:
        return json.dumps({"ops": [{"op": "append_section", "text": "Merged note."}]})
    heading = re.search(r"^# (.+)$", content, re.MULTILINE)
    if not heading:
        return "[]"
    return json.dumps(
        [
            {
                "name": heading.group(1).strip(),
                "entity_type": "concept",
                "tags": [],
                "access": "internal",
                "observations": f"Facts about {heading.group(1).strip()}.",
            }
        ]
    )


@pytest.mark.parametrize(("script", "export", "extra", "source"), CASES)
def test_compile_of_the_output_produces_pages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    script: Path,
    export: Path,
    extra: list[str],
    source: str,
) -> None:
    import anthropic

    from athenaeum.librarian import run

    kb = tmp_path / "kb"
    assert athenaeum_main(["init", "--path", str(kb)]) == 0
    assert _run(script, export, kb, *extra).returncode == 0

    fake = FakeLLMClient(responder=_compile_responder)
    monkeypatch.setattr(anthropic, "Anthropic", fake)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-fake-api-key-not-real")

    wiki = kb / "wiki"
    before = {p.name for p in wiki.glob("*.md")}
    code = run(
        raw_root=kb / "raw",
        wiki_root=wiki,
        knowledge_root=kb,
        max_api_calls=50,
        provider_override="api",
    )
    assert code == 0
    pages = {p.name for p in wiki.glob("*.md") if not p.name.startswith("_")} - before
    assert pages, "the compile run produced no pages"
    assert fake.calls, "the stubbed model was never called"


# --- behaviour the issue also asks for ---------------------------------------------


@pytest.mark.parametrize(("script", "export", "extra", "source"), CASES)
def test_dry_run_writes_nothing(
    tmp_path: Path, script: Path, export: Path, extra: list[str], source: str
) -> None:
    kb = _kb(tmp_path)
    proc = _run(script, export, kb, *extra, "--dry-run")
    assert proc.returncode == 0
    assert "dry_run=yes" in proc.stdout
    assert _all_files(kb) == []


def test_linkedin_limit_and_messages_off_by_default(tmp_path: Path) -> None:
    kb = _kb(tmp_path)
    proc = _run(LINKEDIN, LINKEDIN_EXPORT, kb, "--limit", "2")
    assert proc.returncode == 0
    assert "messages=off" in proc.stdout
    files = _records(kb, "linkedin")
    assert len(files) == 2
    assert not any("LinkedIn conversation" in f.read_text(encoding="utf-8") for f in files)
    full = _kb(tmp_path / "full")
    _run(LINKEDIN, LINKEDIN_EXPORT, full)
    assert len(_records(full, "linkedin")) == 3  # connections only


def test_linkedin_record_content(tmp_path: Path) -> None:
    kb = _kb(tmp_path)
    assert _run(LINKEDIN, LINKEDIN_EXPORT, kb).returncode == 0
    text = "\n".join(p.read_text(encoding="utf-8") for p in _records(kb, "linkedin"))
    assert "Zephyr Gauges Ltd" in text and "Calibration Lead" in text
    assert "Connected on: 2025-01-05" in text
    assert 'source: "external:https://www.linkedin.com/in/ada-fixturewright-example"' in text
    # The contract has no field for a contact's address: it is left out.
    assert "fixture-widgets.example" not in text
    assert "Notes:" not in text


def test_slack_without_channel_lists_and_writes_nothing(tmp_path: Path) -> None:
    kb = _kb(tmp_path)
    proc = _run(SLACK, SLACK_EXPORT, kb)
    assert proc.returncode == 0
    assert "channel general: 4 messages" in proc.stdout
    assert "channel kiln-ops: 1 messages" in proc.stdout
    assert "channel quiet-room: 0 messages" in proc.stdout
    assert _all_files(kb) == []


def test_slack_filters_resolves_names_and_groups_by_month(tmp_path: Path) -> None:
    kb = _kb(tmp_path)
    assert _run(SLACK, SLACK_EXPORT, kb, "--channel", "general").returncode == 0
    files = _records(kb, "slack")
    assert len(files) == 2  # January and February
    text = "\n".join(f.read_text(encoding="utf-8") for f in files)
    assert "Dana F:" in text  # profile.display_name wins
    assert "Eli Sample:" in text  # empty display_name falls back to real_name
    assert "@Eli Sample" in text  # mention resolved
    assert "has joined" not in text and "has left" not in text
    assert "Build 42" not in text
    assert "U001" not in text
    assert sorted(_sources(files)) == [
        "document:slack-export:C001:2026-01",
        "document:slack-export:C001:2026-02",
    ]


def test_slack_limit_and_unknown_channel(tmp_path: Path) -> None:
    kb = _kb(tmp_path)
    assert _run(SLACK, SLACK_EXPORT, kb, "--channel", "general", "--limit", "1").returncode == 0
    assert len(_records(kb, "slack")) == 1
    bad = _run(SLACK, SLACK_EXPORT, _kb(tmp_path / "x"), "--channel", "nope")
    assert bad.returncode != 0 and "nope" in bad.stderr


# --- zip input and zip-slip ---------------------------------------------------------


@pytest.mark.parametrize(("script", "export", "extra", "source"), CASES)
@pytest.mark.parametrize("wrap", ["", "export-folder"], ids=["flat", "wrapped"])
def test_zip_input_matches_directory_input(
    tmp_path: Path, script: Path, export: Path, extra: list[str], source: str, wrap: str
) -> None:
    archive = _zip_of(export, tmp_path / "export.zip", wrap=wrap)
    from_zip, from_dir = _kb(tmp_path / "z"), _kb(tmp_path / "d")
    assert _run(script, archive, from_zip, *extra).returncode == 0
    assert _run(script, export, from_dir, *extra).returncode == 0
    assert sorted(_sources(_records(from_zip, source))) == sorted(
        _sources(_records(from_dir, source))
    )
    assert len(_records(from_zip, source)) == len(_records(from_dir, source))


@pytest.mark.parametrize(("script", "export", "extra", "source"), CASES)
@pytest.mark.parametrize("member", ["../escape.txt", "/abs-escape.txt", "a/../../escape.txt"])
def test_zip_slip_is_refused(
    tmp_path: Path, script: Path, export: Path, extra: list[str], source: str, member: str
) -> None:
    archive = _zip_of(export, tmp_path / "export.zip")
    with zipfile.ZipFile(archive, "a") as zf:
        zf.writestr(member, "x")
    kb = _kb(tmp_path / "kb-dir")
    proc = _run(script, archive, kb, *extra)
    assert proc.returncode != 0
    assert "escapes" in proc.stderr
    assert _all_files(kb) == []
    assert not (tmp_path / "escape.txt").exists()
