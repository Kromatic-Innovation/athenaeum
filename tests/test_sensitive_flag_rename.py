# SPDX-License-Identifier: Apache-2.0
"""One name for the sensitive-read flag (issues athenaeum#3163, athenaeum#3378).

``include_sensitive`` is the one spelling on ``recall``, ``read_entity``,
``enumerate_entities``, ``athenaeum recall|entity|enumerate`` and the served
ceiling ``serve.sensitive_reads``. The old spellings (``with_pii``,
``include_excluded``, their command-line flags, ``--excluded-fields``,
``ATHENAEUM_SERVE_EXCLUDED_FIELDS`` and the ``serve.excluded_fields`` yaml
key) are removed, and each fails with a message naming its replacement.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import pii
from athenaeum._cmd_enumerate import cmd_enumerate
from athenaeum._cmd_query import cmd_entity, cmd_recall
from athenaeum.config import (
    _REMOVED_CONFIG_KEYS,
    find_removed_config_keys,
    resolve_serve_sensitive_reads,
)
from athenaeum.remote_policy import RemotePolicyError
from athenaeum.storage.value_routing import _route_values


def _store(root: Path) -> Any:
    """The store of the knowledge root *root*, as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    return facade_for(root)


def _root_store(raw: Path, wiki: Path) -> Any:
    """The store of the knowledge root holding *raw* (``<root>/raw``) and *wiki*
    (``<root>/wiki``), as a command opens it (athenaeum#3919)."""
    from athenaeum.storage import facade_for

    assert wiki.name == "wiki" and raw == wiki.parent / "raw", (raw, wiki)
    return facade_for(wiki.parent)


EXCLUDED_CONFIG: dict[str, object] = {
    "storage": {
        "mapping": {"pii": "excluded"},
        "routes": [
            {
                "page_type": "person",
                "fields": ["emails", "phones", "former_emails", "alt_emails"],
                "to": ["excluded"],
            }
        ],
    }
}
EMAIL = "alex@example.org"


@pytest.fixture
def corpus(tmp_path: Path) -> Path:
    knowledge = tmp_path / "knowledge"
    wiki = knowledge / "wiki"
    wiki.mkdir(parents=True)
    (knowledge / "athenaeum.yaml").write_text(
        (
            "storage:\n  mapping:\n    pii: excluded\n"
            "  routes:\n"
            "    - page_type: person\n"
            "      fields: [emails, phones, former_emails, alt_emails]\n"
            "      to: [excluded]\n"
        ),
        encoding="utf-8",
    )
    (wiki / "alex.md").write_text(
        "---\nuid: alex\nname: Alex Widget\ntype: person\n---\n\n"
        "Alex Widget works on widget calibration.\n",
        encoding="utf-8",
    )
    root = pii.contacts_surface_root(_store(knowledge), EXCLUDED_CONFIG)
    root.mkdir(parents=True, exist_ok=True)
    (root / "alex-contact.md").write_text(
        f"---\nuid: alex\npii: true\nemails:\n  - {EMAIL}\n---\n\nArchival data.\n",
        encoding="utf-8",
    )
    return knowledge


def _server(knowledge: Path):
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server

    raw = knowledge / "raw"
    raw.mkdir(parents=True, exist_ok=True)
    return create_server(_root_store(raw, knowledge / "wiki"), config=EXCLUDED_CONFIG)


def _tool(server, name: str):
    async def _run():
        return next(t for t in await server.list_tools() if t.name == name)

    return asyncio.run(_run())


def _call(server, name: str, arguments: dict[str, object]):
    """Call a tool through the server's middleware, as an MCP client does."""
    from fastmcp import Client

    async def _run():
        async with Client(server) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)

    return asyncio.run(_run())


class TestMcpRecall:
    def test_new_name_returns_values(self, corpus: Path) -> None:
        out = _tool(_server(corpus), "recall").fn("widget", include_sensitive=True)
        assert EMAIL in out

    def test_old_name_is_refused_naming_the_replacement(self, corpus: Path) -> None:
        result = _call(_server(corpus), "recall", {"query": "widget", "with_pii": True})
        assert result.is_error
        text = result.content[0].text
        assert "with_pii" in text and "include_sensitive" in text

    def test_old_name_is_not_in_the_schema(self, corpus: Path) -> None:
        props = _tool(_server(corpus), "recall").parameters["properties"]
        assert "with_pii" not in props and "include_sensitive" in props

    def test_description_and_parameter_agree(self, corpus: Path) -> None:
        tool = _tool(_server(corpus), "recall")
        described = tool.parameters["properties"]["include_sensitive"].get("description", "")
        assert "SENSITIVE" in described or "sensitive" in described


class TestMcpReadEntity:
    def _read(self, corpus: Path, **kwargs: object) -> dict:
        return json.loads(_tool(_server(corpus), "read_entity").fn("alex", "person", **kwargs))

    def test_new_name_returns_values(self, corpus: Path) -> None:
        payload = self._read(corpus, include_sensitive=True)
        assert EMAIL in json.dumps(payload["contact"])

    def test_default_withholds(self, corpus: Path) -> None:
        assert EMAIL not in json.dumps(self._read(corpus))

    def test_old_name_is_refused_naming_the_replacement(self, corpus: Path) -> None:
        result = _call(
            _server(corpus),
            "read_entity",
            {"uid": "alex", "entity_class": "person", "include_excluded": True},
        )
        assert result.is_error
        text = result.content[0].text
        assert "include_excluded" in text and "include_sensitive" in text

    def test_old_name_is_not_in_the_schema(self, corpus: Path) -> None:
        props = _tool(_server(corpus), "read_entity").parameters["properties"]
        assert "include_excluded" not in props and "include_sensitive" in props


class TestMcpEnumerate:
    def test_new_name_has_no_notice(self, corpus: Path) -> None:
        out = _tool(_server(corpus), "enumerate_entities").fn("person", include_sensitive=True)
        assert "deprecation_notice" not in out and "error" not in out

    def test_old_name_is_refused_naming_the_replacement(self, corpus: Path) -> None:
        result = _call(
            _server(corpus), "enumerate_entities", {"entity_type": "person", "with_pii": True}
        )
        assert result.is_error
        text = result.content[0].text
        assert "with_pii" in text and "include_sensitive" in text

    def test_gated_field_error_names_the_new_flag(self, corpus: Path) -> None:
        out = _tool(_server(corpus), "enumerate_entities").fn(
            "person", fields=["google_contact_x"]
        )
        assert "include_sensitive" in out["error"]
        assert "with_pii" not in out["error"]


class TestCli:
    def _recall_ns(self, knowledge: Path, **kw: object) -> argparse.Namespace:
        return argparse.Namespace(
            path=knowledge,
            query="widget",
            top_k=5,
            cache_dir=knowledge / ".cache",
            backend="keyword",
            audience=None,
            as_of=None,
            usage_class=[],
            include_sensitive=kw.get("include_sensitive", False),
        )

    def test_recall_new_flag(self, corpus: Path, capsys: pytest.CaptureFixture[str]) -> None:
        assert cmd_recall(self._recall_ns(corpus, include_sensitive=True)) == 0
        captured = capsys.readouterr()
        assert EMAIL in captured.out and captured.err == ""

    def test_entity_new_flag(self, corpus: Path, capsys: pytest.CaptureFixture[str]) -> None:
        ns = argparse.Namespace(
            path=corpus,
            uid="alex",
            entity_class="person",
            usage_class=[],
            include_sensitive=True,
        )
        assert cmd_entity(ns) == 0
        captured = capsys.readouterr()
        assert EMAIL in captured.out and captured.err == ""

    def test_enumerate_new_flag(
        self, corpus: Path, capsys: pytest.CaptureFixture[str], tmp_path: Path
    ) -> None:
        def ns(**kw: object) -> argparse.Namespace:
            return argparse.Namespace(
                entity_type="person",
                where=[],
                sort_key="name",
                ascending=False,
                limit=50,
                cursor=None,
                field=["google_contact_x"],
                include_split=False,
                audience=None,
                path=corpus,
                cache_dir=tmp_path / "cache",
                include_sensitive=kw.get("include_sensitive", False),
            )

        assert cmd_enumerate(ns(include_sensitive=True)) == 0
        assert capsys.readouterr().err == ""
        assert cmd_enumerate(ns()) == 1
        assert "include_sensitive" in capsys.readouterr().err

    @pytest.mark.parametrize(
        ("argv", "flag", "replacement"),
        [
            (["recall", "x", "--with-pii"], "--with-pii", "--include-sensitive"),
            (["recall", "x", "--with-pii=1"], "--with-pii", "--include-sensitive"),
            (
                ["entity", "--uid", "a", "--include-excluded"],
                "--include-excluded",
                "--include-sensitive",
            ),
            (["enumerate", "--type", "person", "--with-pii"], "--with-pii", "--include-sensitive"),
            (["serve", "--excluded-fields", "off"], "--excluded-fields", "--sensitive-reads"),
        ],
    )
    def test_removed_flag_fails_naming_the_replacement(
        self,
        argv: list[str],
        flag: str,
        replacement: str,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        from athenaeum.cli import main

        assert main(argv) == 2
        err = capsys.readouterr().err
        assert f"`{flag}` was removed" in err and f"`{replacement}`" in err

    def test_parsers_accept_the_new_spelling_only(self) -> None:
        from athenaeum.cli import build_parser

        parser = build_parser()
        for argv in (
            ["recall", "x", "--include-sensitive"],
            ["entity", "--uid", "a", "--include-sensitive"],
            ["enumerate", "--type", "person", "--include-sensitive"],
            ["serve", "--sensitive-reads", "off"],
        ):
            parser.parse_args(argv)
        for argv in (
            ["recall", "x", "--with-pii"],
            ["entity", "--uid", "a", "--include-excluded"],
            ["enumerate", "--type", "person", "--with-pii"],
            ["serve", "--excluded-fields", "off"],
        ):
            with pytest.raises(SystemExit):
                parser.parse_args(argv)


class TestServeCeiling:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ATHENAEUM_SERVE_SENSITIVE_READS", raising=False)
        monkeypatch.delenv("ATHENAEUM_SERVE_EXCLUDED_FIELDS", raising=False)

    def test_yaml_key(self) -> None:
        assert resolve_serve_sensitive_reads({"serve": {"sensitive_reads": "off"}}) is False
        assert resolve_serve_sensitive_reads({"serve": {"sensitive_reads": "on"}}) is True
        assert resolve_serve_sensitive_reads({}) is None

    def test_old_yaml_key_is_refused_with_the_replacement(self) -> None:
        with pytest.raises(RemotePolicyError, match=r"serve\.sensitive_reads"):
            resolve_serve_sensitive_reads({"serve": {"excluded_fields": "off"}})

    def test_old_key_is_registered_as_removed(self) -> None:
        assert "serve.excluded_fields" in _REMOVED_CONFIG_KEYS
        found = find_removed_config_keys({"serve": {"excluded_fields": "on"}})
        assert [k for k, _ in found] == ["serve.excluded_fields"]
        assert "serve.sensitive_reads" in found[0][1]

    def test_new_env_var(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ATHENAEUM_SERVE_SENSITIVE_READS", "off")
        assert resolve_serve_sensitive_reads({}) is False

    def test_old_env_var_is_refused_with_the_replacement(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("ATHENAEUM_SERVE_EXCLUDED_FIELDS", "off")
        with pytest.raises(RemotePolicyError, match="ATHENAEUM_SERVE_SENSITIVE_READS"):
            resolve_serve_sensitive_reads({})

    def test_serve_parser_has_only_the_new_flag(self) -> None:
        from athenaeum.cli import build_parser

        ns = build_parser().parse_args(["serve", "--sensitive-reads", "off"])
        assert ns.sensitive_reads == "off"
        assert not hasattr(ns, "excluded_fields")


class TestRemovedCommandAlias:
    def test_retire_pages_fails_naming_retire(self, capsys: pytest.CaptureFixture[str]) -> None:
        from athenaeum.cli import build_parser, main

        assert main(["retire-pages", "--uids", "a"]) == 2
        err = capsys.readouterr().err
        assert "`athenaeum retire-pages` was removed" in err and "`athenaeum retire`" in err
        with pytest.raises(SystemExit):
            build_parser().parse_args(["retire-pages", "--uids", "a"])


class TestAgentFacingCopy:
    def test_remote_instructions_use_the_new_name_only(self) -> None:
        from athenaeum.mcp_server import remote_server_instructions

        text = remote_server_instructions()
        assert "include_sensitive" in text
        assert "with_pii" not in text and "include_excluded" not in text

    def test_read_entity_description_uses_the_new_name(self) -> None:
        from athenaeum.mcp_server import read_entity_tool_docstring

        doc = read_entity_tool_docstring()
        assert "include_sensitive" in doc
        assert "recall(include_sensitive=True)" in doc


class TestPointerResolution:
    """AC5: the entity read resolves a routed-value pointer under the same flag."""

    # Value routing needs a rule for each class it routes (athenaeum#3168).
    ROUTING = {
        "sensitivity": {"routing": {"enabled": True}},
        "storage": {"routes": [{"sensitivity_class": "pii", "to": ["excluded"]}]},
    }

    def _page_with_pointer(self, knowledge: Path) -> str:
        pointered = _route_values(
            raw_ref="src/a.md",
            text=f"Reach {EMAIL} please.",
            frontmatter={},
            config=self.ROUTING,
            knowledge_root=knowledge,
        )
        assert EMAIL not in pointered
        wiki = knowledge / "wiki"
        wiki.mkdir(parents=True, exist_ok=True)
        (wiki / "carol.md").write_text(
            f"---\nuid: carol\nname: Carol\ntype: person\n---\n\n{pointered}\n", encoding="utf-8"
        )
        return pointered

    def test_pointer_text_names_a_callable_read(self, tmp_path: Path) -> None:
        pointered = self._page_with_pointer(tmp_path)
        assert "resolve_sensitive_record" not in pointered
        assert "include_sensitive=true" in pointered

    def test_read_entity_resolves_pointer_only_with_the_flag(self, tmp_path: Path) -> None:
        from athenaeum.mcp_server import entity_read

        self._page_with_pointer(tmp_path)
        withheld = json.loads(
            entity_read(tmp_path, "carol", page_class="person", config=self.ROUTING)
        )
        assert EMAIL not in withheld["body"]
        shown = json.loads(
            entity_read(
                tmp_path,
                "carol",
                page_class="person",
                config=self.ROUTING,
                include_excluded=True,
            )
        )
        assert EMAIL in shown["body"]

    def test_the_serve_pin_keeps_pointers_unresolved(self, tmp_path: Path) -> None:
        from athenaeum.mcp_server import entity_read

        self._page_with_pointer(tmp_path)
        pinned = json.loads(
            entity_read(
                tmp_path,
                "carol",
                page_class="person",
                config=self.ROUTING,
                include_excluded=True,
                sensitive_reads=False,
            )
        )
        assert EMAIL not in pinned["body"]

    def _resolve(self, text: str, knowledge: Path) -> str:
        import tempfile

        from athenaeum.request_context import Caller, acting_as
        from athenaeum.storage.facade import open_store

        with tempfile.TemporaryDirectory() as cache:
            store = open_store(self.ROUTING, knowledge, cache_dir=cache)
            with acting_as(Caller.system("cli")):
                return store.vault.resolve(text)

    def test_legacy_pointer_wording_still_resolves(self, tmp_path: Path) -> None:
        pointered = self._page_with_pointer(tmp_path)
        legacy = pointered.replace(
            "read this page with include_sensitive=true to resolve",
            "resolve via athenaeum.sensitivity_routing.resolve_sensitive_record()",
        )
        assert legacy != pointered
        assert EMAIL in self._resolve(legacy, tmp_path)

    def test_unresolvable_pointer_is_left_in_place(self, tmp_path: Path) -> None:
        bogus = (
            f"[sensitive:pii:{'a' * 32} — value withheld; "
            "read this page with include_sensitive=true to resolve]"
        )
        assert self._resolve(bogus, tmp_path) == bogus


class TestEvalHarnessFlag:
    """The eval harness reads the new flag and its deprecated names alike."""

    def test_explicit_null_new_name_falls_back_to_legacy(self) -> None:
        from tests.evals.rollout import _sensitive_flag

        assert _sensitive_flag({"include_sensitive": None, "with_pii": True}, "with_pii")
        assert _sensitive_flag({"include_excluded": True}, "include_excluded")
        assert _sensitive_flag({"include_sensitive": True}, "with_pii")
        assert not _sensitive_flag({}, "with_pii")
        assert not _sensitive_flag({"include_sensitive": False, "with_pii": None}, "with_pii")
