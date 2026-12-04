# SPDX-License-Identifier: Apache-2.0
"""Tests for the synthetic minimal source adapter (issue athenaeum#419).

Exercises ``examples/adapters/minimal_adapter.py`` against a scratch knowledge
root and asserts it honours the Lane-A raw-intake contract documented in
``docs/extending/adapter-contract.md``: correct location, canonical filename, valid
frontmatter with declared provenance, path-safety, and discoverability by the
librarian's ``discover_raw_files``.
"""

from __future__ import annotations

import ast
import importlib.util
import re
from pathlib import Path

import pytest

from athenaeum import parse_frontmatter
from athenaeum.cli import main as athenaeum_main
from athenaeum.intake import RAW_FILE_RE as ENGINE_RAW_FILE_RE
from athenaeum.librarian import RAW_FILE_RE, discover_raw_files

_ADAPTER_PATH = (
    Path(__file__).resolve().parent.parent
    / "examples"
    / "adapters"
    / "minimal_adapter.py"
)


def _load_adapter():
    """Import the example module by path (it lives outside the package)."""
    spec = importlib.util.spec_from_file_location("minimal_adapter", _ADAPTER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_adapter_file_exists() -> None:
    assert _ADAPTER_PATH.is_file(), f"missing example adapter at {_ADAPTER_PATH}"


def test_write_raw_intake_lands_in_lane_a(tmp_path: Path) -> None:
    adapter = _load_adapter()
    written = adapter.write_raw_intake(
        tmp_path,
        source="press-releases",
        name="acme-widget-launch",
        description="Synthetic fact.",
        source_type="external",
        source_ref="https://example.com/press/widget-launch",
        body="# Acme Widget launch\n\nAcme announced the Widget on 2026-01-15.",
    )

    # Location convention: raw/<source>/<file>.
    assert written.parent == tmp_path / "raw" / "press-releases"
    # Canonical filename the librarian recognises.
    assert RAW_FILE_RE.match(written.name), written.name

    meta, body = parse_frontmatter(written.read_text(encoding="utf-8"))
    # Provenance is declared and cites the ultimate source, not the raw file.
    assert meta["source"] == "external:https://example.com/press/widget-launch"
    assert "raw/" not in str(meta["source"])
    assert meta["name"] == "acme-widget-launch"
    assert "Acme announced the Widget" in body


def test_written_file_is_discovered_by_librarian(tmp_path: Path, content_reader) -> None:
    adapter = _load_adapter()
    adapter.write_raw_intake(
        tmp_path,
        source="notes",
        source_type="external",
        source_ref="https://example.com/a",
        body="A synthetic fact.",
    )

    found = discover_raw_files(tmp_path / "raw", reader=content_reader)
    assert len(found) == 1
    raw = found[0]
    assert raw.source == "notes"
    assert raw.timestamp and raw.uuid8  # parsed from the canonical filename


def test_repeated_writes_are_append_only(tmp_path: Path, content_reader) -> None:
    """Two writes of the same fact produce two distinct files, never a clobber."""
    adapter = _load_adapter()
    first = adapter.write_raw_intake(
        tmp_path,
        source="notes",
        source_type="external",
        source_ref="https://example.com/a",
        body="Same fact.",
    )
    second = adapter.write_raw_intake(
        tmp_path,
        source="notes",
        source_type="external",
        source_ref="https://example.com/a",
        body="Same fact.",
    )
    assert first != second
    assert first.exists() and second.exists()
    assert len(discover_raw_files(tmp_path / "raw", reader=content_reader)) == 2


def test_empty_source_name_is_rejected(tmp_path: Path) -> None:
    adapter = _load_adapter()
    with pytest.raises(ValueError):
        adapter.write_raw_intake(
            tmp_path,
            source="///",  # sanitizes to empty
            source_type="external",
            source_ref="https://example.com/a",
            body="x",
        )


@pytest.mark.parametrize(
    "filename",
    [
        "20260115T120000Z-deadbeef.md",  # canonical, documented shape
        "20260115T120000Z-deadbeef.jsonl",  # batch-correction shape (athenaeum#797)
        "20260115T120000-deadbeef.MD",  # no trailing Z; uppercase extension
        "not-a-raw-filename.md",  # does not match either pattern
        "20260115T120000Z-deadbeef.txt",  # right shape, wrong extension
    ],
)
def test_example_raw_file_re_matches_the_engine(filename: str) -> None:
    """``adapter-contract.md``/athenaeum#2442: the example's documented
    filename pattern must never drift from ``athenaeum.intake.RAW_FILE_RE``
    (re-exported as ``athenaeum.librarian.RAW_FILE_RE``) -- feed the SAME
    filename, including the ``.jsonl`` raw shape, through both and assert
    they agree, so a future engine change that the example misses fails
    this test instead of silently documenting a stale contract.
    """
    adapter = _load_adapter()
    example_match = adapter.RAW_FILE_RE.match(filename)
    engine_match = ENGINE_RAW_FILE_RE.match(filename)
    assert (example_match is None) == (engine_match is None), filename
    if example_match is not None:
        assert example_match.groups() == engine_match.groups()


def test_main_writes_and_reports(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    adapter = _load_adapter()
    rc = adapter.main([str(tmp_path), "--source", "notes"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "wrote raw intake file:" in out
    files = list((tmp_path / "raw" / "notes").glob("*.md"))
    assert len(files) == 1
    assert RAW_FILE_RE.match(files[0].name)


def test_example_imports_nothing_from_athenaeum() -> None:
    """The contract needs no engine code: the example uses the standard library only."""
    tree = ast.parse(_ADAPTER_PATH.read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
    offenders = [m for m in imported if m.split(".")[0] == "athenaeum"]
    assert offenders == []


def test_example_output_passes_intake_check(
    tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    """Run the example, then `athenaeum intake check` on what it wrote: exit code 0."""
    adapter = _load_adapter()
    assert adapter.main([str(tmp_path), "--source", "notes"]) == 0
    capsys.readouterr()
    raw_dir = str(tmp_path / "raw" / "notes")
    rc = athenaeum_main(["intake", "check", "--path", str(tmp_path), raw_dir])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "prose (ordinary intake)" in out
    assert "0 error(s), 0 warning(s)" in out


def test_example_quotes_special_characters_in_frontmatter(tmp_path: Path) -> None:
    adapter = _load_adapter()
    tricky = 'Acme: "Widget" # launch\n- second line'
    written = adapter.write_raw_intake(
        tmp_path,
        source="notes",
        name=tricky,
        description="it's: a #test",
        source_type="external",
        source_ref="https://example.com/a?b=c#d",
        body="Body.",
    )
    meta, body = parse_frontmatter(written.read_text(encoding="utf-8"))
    assert meta["name"] == tricky
    assert meta["description"] == "it's: a #test"
    assert meta["source"] == "external:https://example.com/a?b=c#d"
    assert body.strip() == "Body."


_REPO = _ADAPTER_PATH.parent.parent.parent
_CONTRACT = _REPO / "docs" / "extending" / "adapter-contract.md"
_SKILL = _REPO / "skills" / "adapter-authoring" / "SKILL.md"


def test_contract_filename_literal_equals_the_engine_pattern() -> None:
    """The contract document spells out the filename pattern; it must be the engine's."""
    text = _CONTRACT.read_text(encoding="utf-8")
    blocks = re.findall(r"```\n(\^\(.*\$)\n```", text)
    assert blocks, "the contract must show the filename pattern as a literal"
    assert blocks == [ENGINE_RAW_FILE_RE.pattern]
    assert ENGINE_RAW_FILE_RE.flags & re.IGNORECASE


@pytest.mark.parametrize("path", [_CONTRACT, _SKILL])
def test_contract_and_skill_do_not_tell_a_producer_to_import_the_engine(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    for symbol in ("render_frontmatter", "parse_frontmatter", "write_raw_intake", "generate_uid"):
        assert symbol not in text, f"{path.name} names {symbol}"
    assert not re.search(r"^\s*(import|from) athenaeum", text, re.MULTILINE)
