# SPDX-License-Identifier: Apache-2.0
"""The served copy about ``include_sensitive`` agrees with the tool list
(athenaeum#3795).

Four tools take a parameter named ``include_sensitive``. The server
instructions used to call ``recall`` / ``read_entity`` the ONE path to
sensitive fields, which a reader of the tool list could not square with the
other two, and ``list_pending_decisions``'s parameter had no description.
Both are read off a live server under the local and the remote profile, the
way a client is served them.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from athenaeum.storage import facade_for

FLAG = "include_sensitive"


def _served(tmp_path: Path, profile: str) -> tuple[str, list[Any]]:
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server
    from athenaeum.remote_policy import build_remote_policy
    from athenaeum.request_context import RequestContext, acting_as

    root = tmp_path / profile
    (root / "raw").mkdir(parents=True)
    (root / "wiki").mkdir()
    kwargs: dict[str, Any] = {}
    if profile == "remote":
        kwargs["remote_policy"] = build_remote_policy(profile="remote")
    with acting_as(RequestContext.system("cli")):
        server = create_server(
            facade_for(root), cache_dir=root / "cache", **kwargs
        )
        tools = asyncio.run(server.list_tools())
    return server.instructions or "", tools


def _flag_tools(tools: list[Any]) -> dict[str, dict]:
    return {
        tool.name: ((tool.parameters or {}).get("properties") or {})[FLAG]
        for tool in tools
        if FLAG in ((tool.parameters or {}).get("properties") or {})
    }


def _sensitive_passage(instructions: str) -> str:
    """The instructions text that talks about the flag (a paragraph or bullet)."""
    blocks = [b for b in re.split(r"\n\s*\n|\n- ", instructions) if FLAG in b]
    assert blocks, "the instructions never mention include_sensitive"
    return "\n".join(blocks)


@pytest.mark.parametrize("profile", ["local", "remote"])
def test_every_include_sensitive_parameter_is_described(tmp_path: Path, profile: str) -> None:
    _, tools = _served(tmp_path, profile)
    flagged = _flag_tools(tools)
    assert {"recall", "read_entity", "enumerate_entities", "list_pending_decisions"} <= set(
        flagged
    ), sorted(flagged)
    undescribed = [name for name, schema in flagged.items() if not schema.get("description")]
    assert undescribed == []


@pytest.mark.parametrize("profile", ["local", "remote"])
def test_list_pending_decisions_flag_names_its_field_correction_scope(
    tmp_path: Path, profile: str
) -> None:
    """athenaeum#3930: the served parameter text leads with this tool's narrow meaning."""
    _, tools = _served(tmp_path, profile)
    tool = next(t for t in tools if t.name == "list_pending_decisions")
    described = _flag_tools(tools)["list_pending_decisions"]["description"]
    first = re.split(r"(?<=\.)\s", " ".join(described.split()))[0]
    assert "field-correction" in first, described
    assert "redaction marker" in first, described
    assert "recall" in described and "read_entity" in described, described
    text = " ".join((tool.description or "").split())
    assert text.index("shows three things: the proposed value of a field-correction") < text.index(
        "A field-correction question"
    )
    assert "to a local caller, each value an item's text holds a" in text


def _check_passage(passage: str, flag_tool_names: list[str]) -> None:
    """The one assertion path for the sensitive-fields passage, real test and control alike."""
    missing = [name for name in flag_tool_names if f"`{name}`" not in passage]
    assert missing == [], passage
    # The sentence no longer names a single path while four tools take the flag.
    assert not re.search(r"\bone path\b|\bonly path\b", passage, re.IGNORECASE), passage
    assert "excluded surface" in passage, "the do-not-open-directly instruction was dropped"


@pytest.mark.parametrize("profile", ["local", "remote"])
def test_instructions_name_every_tool_that_takes_the_flag(tmp_path: Path, profile: str) -> None:
    instructions, tools = _served(tmp_path, profile)
    _check_passage(_sensitive_passage(instructions), list(_flag_tools(tools)))


def test_passage_check_fails_on_the_old_wording() -> None:
    """Negative control: the wording this issue replaced fails the same check."""
    old = (
        "Sensitive/withheld fields are read through ONE path: `recall` with "
        "`include_sensitive=True` when you are searching, or `read_entity` (same "
        "flag) when you already have a uid. Never open an excluded surface directly."
    )
    with pytest.raises(AssertionError):
        _check_passage(
            _sensitive_passage(old),
            ["recall", "read_entity", "enumerate_entities", "list_pending_decisions"],
        )
