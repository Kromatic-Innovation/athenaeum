# SPDX-License-Identifier: Apache-2.0
"""Handshake-latency regression guard for ``athenaeum serve`` (issue athenaeum#1194).

The bug this file exists to prevent: ``create_server`` ran a corpus-proportional
scan (``resolve_entity_classes`` — one YAML parse per page) *before* ``serve``
could answer the MCP ``initialize`` request. Against the real 23.1k-page corpus
that was 28.4s of user CPU, which blew every MCP client's 30s connect budget, so
the athenaeum server failed to connect in EVERY session and ``remember`` /
``recall`` were silently unavailable.

Why the pre-existing coverage could not catch it (issue athenaeum#1194's own
analysis, and the same shape as athenaeum#1167): ``athenaeum test-mcp``'s
``create_server`` case builds a THREE-PAGE synthetic temp dir. The cost is
corpus-proportional, so a check that green-lights against a 3-page corpus is
structurally incapable of observing a 23k-page failure. Hence the
production-scale fixture below — generated, never the operator's live
``~/knowledge``, which CI cannot see and which no test may depend on.

Two independent guards, deliberately:

1. :class:`TestConstructionDoesNotScanTheCorpus` — STRUCTURAL, and the durable
   one. It asserts the resolver is not *called* during construction, by making
   a call fail the test outright. Cannot flake on machine speed, and states the
   invariant ("no corpus-wide work on the handshake path") directly rather than
   through a proxy.
2. :class:`TestHandshakeLatencyAtProductionScale` — the issue's literal AC, in
   wall-clock, against ~20k pages. Post-fix construction is O(1) in corpus size
   — it reads one small ``types.md`` — so it does not depend on the CI runner's
   PyYAML having the libyaml extension, and the threshold sits far from BOTH
   sides: measured here at 0.02s post-fix and 17.04s pre-fix, against a 3s
   budget.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

#: Page count for the generated corpus. The real corpus that triggered
#: athenaeum#1194 was 23.5k pages; 20k reproduces the failure with margin while
#: keeping fixture generation to a couple of seconds.
PRODUCTION_SCALE_PAGES = 20_000

#: Wall-clock ceiling for ``create_server`` against that corpus. The MCP client
#: budget is 30s for the WHOLE connect; this is deliberately far tighter.
#:
#: Chosen from measurements on both sides of the fix against this exact
#: fixture: post-fix construction is 0.02s (it is O(1) in corpus size — one
#: ``types.md`` read — not merely faster), pre-fix it was 17.04s. So the
#: threshold sits ~150x above the passing case and ~5.7x below the failing one,
#: which is what makes it both sensitive and immune to a slow or loaded runner.
#:
#: Note this is the SECONDARY guard. Sensitivity does not rest on a stopwatch:
#: :class:`TestConstructionDoesNotScanTheCorpus` catches the same regression
#: structurally, on any machine, at any speed.
CONSTRUCTION_BUDGET_SECONDS = 3.0


@pytest.fixture(scope="module")
def production_scale_wiki(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A generated ~20k-page wiki. Module-scoped: generated once, not per test."""
    root = tmp_path_factory.mktemp("prod_scale")
    wiki = root / "wiki"
    wiki.mkdir()
    (wiki / "_schema").mkdir()
    (wiki / "_schema" / "types.md").write_text(
        "| Type |\n|---|\n| person |\n| company |\n| project |\n", encoding="utf-8"
    )
    types = ("person", "company", "project", "auto-memory")
    for i in range(PRODUCTION_SCALE_PAGES):
        # Frontmatter shaped like the real corpus rather than minimally: live
        # pages carry 11-60 keys including nested maps and lists, and the cost
        # this test guards is per-KEY YAML parsing, not per-file. A three-key
        # stub would understate the pre-fix cost and blunt the test.
        (wiki / f"page-{i:05d}.md").write_text(
            f"---\n"
            f"uid: u{i:05d}\n"
            f"type: {types[i % len(types)]}\n"
            f"name: Page {i}\n"
            f"created: 2026-08-30\n"
            f"updated: 2026-08-30\n"
            f"recorded_at: 2026-08-30\n"
            f"memory_class: durable\n"
            f"source: fixture\n"
            f"access: internal\n"
            f"tags: [alpha, beta, gamma]\n"
            f"aliases: [Page{i}, P{i}]\n"
            f"related: [u{(i + 1) % PRODUCTION_SCALE_PAGES:05d}]\n"
            f"field_sources:\n"
            f"  name: fixture\n"
            f"  tags: fixture\n"
            f"---\n\nBody of page {i}.\n",
            encoding="utf-8",
        )
    return root


def _build(root: Path, **kwargs):
    pytest.importorskip("fastmcp")
    from athenaeum.mcp_server import create_server
    from athenaeum.storage import facade_for

    (root / "raw").mkdir(exist_ok=True)
    return create_server(store=facade_for(root), **kwargs)


def _tool_fn(server, name: str):
    import asyncio

    async def _run():
        return (await server.get_tool(name)).fn

    return asyncio.run(_run())


class TestConstructionDoesNotScanTheCorpus:
    """The structural guard — construction must never touch the resolver."""

    def test_create_server_does_not_resolve_entity_classes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Booby-trap the corpus scan. If `create_server` calls it — directly or
        # through the memo — construction raises and this test fails, which is
        # exactly the athenaeum#1194 regression stated as an invariant rather than
        # as a stopwatch reading.
        def _boom(*args: object, **kwargs: object):
            raise AssertionError(
                "resolve_entity_classes must not run during create_server "
                "(issue athenaeum#1194: it is a corpus-wide scan on the MCP "
                "handshake path)"
            )

        import athenaeum.entity_schema as es

        monkeypatch.setattr(es, "resolve_entity_classes", _boom)

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "a.md").write_text(
            "---\nuid: u1\ntype: person\nname: Alice\n---\n\nBody.\n", encoding="utf-8"
        )
        server = _build(tmp_path)
        assert server is not None

    def test_tools_list_does_not_resolve_entity_classes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # `tools/list` is what a client sends immediately after `initialize`, so
        # deferring the scan into a lazily-built TOOL SCHEMA would move the
        # 28s rather than remove it, and the session would still time out.
        import asyncio

        import athenaeum.entity_schema as es

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "a.md").write_text(
            "---\nuid: u1\ntype: person\nname: Alice\n---\n\nBody.\n", encoding="utf-8"
        )
        server = _build(tmp_path)

        def _boom(*args: object, **kwargs: object):
            raise AssertionError(
                "resolve_entity_classes must not run during tools/list"
            )

        monkeypatch.setattr(es, "resolve_entity_classes", _boom)
        tools = asyncio.run(server.list_tools())
        assert {"recall", "entity_schema"} <= {t.name for t in tools}

    def test_entity_schema_tool_does_perform_the_scan(self, tmp_path: Path) -> None:
        # The other half of the contract: the work is DEFERRED, not dropped.
        # An observed-undeclared class can only be known by scanning, so its
        # presence here proves the tool really resolves the corpus.
        from athenaeum.entity_schema import clear_entity_class_cache

        wiki = tmp_path / "wiki"
        wiki.mkdir()
        (wiki / "_schema").mkdir()
        (wiki / "_schema" / "types.md").write_text("| Type |\n|---|\n| person |\n")
        (wiki / "a.md").write_text(
            "---\nuid: u1\ntype: auto-memory\nname: Memory\n---\n\nBody.\n",
            encoding="utf-8",
        )
        clear_entity_class_cache()
        server = _build(tmp_path)
        result = _tool_fn(server, "entity_schema")()
        by_name = {c["name"]: c for c in result["classes"]}
        assert by_name["auto-memory"]["observed"] is True
        assert by_name["auto-memory"]["count"] == 1


class TestHandshakeLatencyAtProductionScale:
    """The issue's literal AC, against a GENERATED production-scale corpus."""

    def test_create_server_is_fast_against_20k_pages(
        self, production_scale_wiki: Path
    ) -> None:
        start = time.perf_counter()
        server = _build(production_scale_wiki)
        elapsed = time.perf_counter() - start
        assert server is not None
        assert elapsed < CONSTRUCTION_BUDGET_SECONDS, (
            f"create_server took {elapsed:.2f}s against "
            f"{PRODUCTION_SCALE_PAGES:,} pages (budget {CONSTRUCTION_BUDGET_SECONDS}s). "
            "Something on the MCP handshake path is doing corpus-proportional "
            "work again — see issue athenaeum#1194."
        )

    def test_declared_classes_still_reach_the_recall_schema(
        self, production_scale_wiki: Path
    ) -> None:
        # Construction got cheap by reading types.md ALONE; prove that the
        # config-derived `type` description athenaeum#964 requires survived it.
        server = _build(production_scale_wiki)
        doc = _tool_fn(server, "recall").__doc__ or ""
        assert "person" in doc
        assert "company" in doc
        assert "project" in doc
