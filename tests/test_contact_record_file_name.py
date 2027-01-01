# SPDX-License-Identifier: Apache-2.0
"""The file of a contact record is named after an address, so an answer without the contact
details does not name it.

Every person, organisation and address here is invented."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastmcp.exceptions import ToolError

from athenaeum import pii
from athenaeum.cli import main
from athenaeum.models import render_frontmatter
from athenaeum.storage import load_config
from tests.privacy_support import (
    GENERAL_EMAIL,
    MAPPED,
    PERSON_UID,
    compile_store,
    opened,
    seed,
    two_notes,
    two_page_model,
)
from tests.test_pointer_compare import ask, serve

NAME = "contact-ada-quill-home-example-com"
ADDRESS = "ada.quill@home.example.com"
ARGUMENTS: dict[str, dict[str, Any]] = {
    "recall": {"query": "Ada Quill"},
    "read_entity": {"uid": PERSON_UID, "entity_class": "person"},
    "enumerate_entities": {"entity_type": "person"},
}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    path = seed(tmp_path / "k", MAPPED)
    (path / "vault").mkdir(exist_ok=True)
    fields = render_frontmatter({"uid": PERSON_UID, "pii": True, "emails": [ADDRESS]})
    (path / "vault" / f"{NAME}.md").write_text(fields + "\n", encoding="utf-8")
    return path


def entity(root: Path, *more: str) -> dict[str, Any]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(
            ["entity", "--uid", PERSON_UID, "--class", "person", *more, "--path", str(root)]
        )
    assert code == 0
    return dict(json.loads(out.getvalue()))


def test_the_file_is_named_only_with_the_contact_details(root: Path) -> None:
    without, given = entity(root), entity(root, "--include-sensitive")
    assert NAME not in json.dumps(without) and without["contact_record_path"] is None
    assert without["contact_record"] is True and without["redactions"]
    assert given["contact_record_path"].endswith(f"{NAME}.md") and given["contact_record"] is True
    (root / "vault" / f"{NAME}.md").unlink()
    assert entity(root)["contact_record"] is False


def test_read_entities_names_no_file(root: Path) -> None:
    with opened(root) as store:
        ((_, read),) = pii.read_entities(
            store,
            load_config(root),
            [PERSON_UID],
            reader=store.content_reader(),
            surface_class="pii",
        )
    assert read is not None and read.contact_record_path is None and read.contact_record is True


@pytest.mark.parametrize("sensitive_reads", [None, True, False], ids=["local", "http", "pinned"])
def test_no_tool_that_only_reads_names_the_file(
    root: Path, monkeypatch: pytest.MonkeyPatch, sensitive_reads: bool | None
) -> None:
    """A run files her address itself, on a record a card points to, and asks about another."""
    (root / "vault" / f"{NAME}.md").unlink()
    two_notes(root)
    compile_store(root, two_page_model(**{GENERAL_EMAIL: "unsure"}), monkeypatch)
    cards = [path.read_text(encoding="utf-8") for path in (root / "vault").rglob("*/*.md")]
    assert any(NAME in card for card in cards) and (root / "vault" / f"{NAME}.md").exists()
    broken = f"---\nuid: {PERSON_UID}\nname: [Ada\n---\n"
    (root / "vault" / f"{NAME}-2.md").write_text(broken, encoding="utf-8")
    server = serve(root, sensitive_reads=sensitive_reads)
    tools = asyncio.run(server.list_tools())
    asked = [t.name for t in tools if t.annotations is not None and t.annotations.readOnlyHint]
    assert {"recall", "read_entity", "list_pending_decisions"} <= set(asked)
    for tool in asked:
        reply = ask(server, tool, **ARGUMENTS.get(tool, {}))
        assert NAME not in reply, tool


def test_a_caller_without_the_right_is_not_told_whether_there_is_a_record(root: Path) -> None:
    reply = ask(serve(root, sensitive_reads=False), "read_entity", **ARGUMENTS["read_entity"])
    assert "contact_details_withheld" in reply
    assert '\\"contact_record\\": null' in reply


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read every file")
def test_an_error_about_a_record_that_may_not_be_opened_does_not_name_it(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The record is hers, and the error comes for whoever is asked about."""
    (root / "vault" / f"{NAME}.md").chmod(0)
    said = []
    for command in (
        ["entity", "--uid", PERSON_UID, "--class", "person"],
        ["recall", "z@x.example.com"],
    ):
        with pytest.raises(PermissionError) as raised:
            main([*command, "--path", str(root)])
        said.append(str(raised.value))
    server = serve(root, sensitive_reads=None)
    for tool, arguments in (
        ("read_entity", ARGUMENTS["read_entity"]),
        ("recall", {"query": "z@x.example.com"}),
    ):
        with pytest.raises(ToolError) as refused:
            ask(server, tool, **arguments)
        said.append(str(refused.value))
    assert all("Permission denied" in text and NAME not in text for text in said)
    assert f"{NAME}.md cannot be opened" in caplog.text
