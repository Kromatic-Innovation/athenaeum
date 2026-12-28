# SPDX-License-Identifier: Apache-2.0
"""The pipeline phases, one entry-point call each (athenaeum#3242).

Each phase seeds its own state and calls the real entry point with every root
under one *knowledge root token*, so one phase failing hides no other. Roots
are passed as paths because that is what the entry points take today; before it
enters the guard a phase opens ``open_facade(config, root)`` and holds it until
the entry point returns, so a path under the token resolves to that store
(athenaeum#3517). The phases report what they touched through
:class:`tests.storage_wave.support.Guard`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import yaml

from athenaeum.storage import facade_for
from tests.storage_wave.support import Guard, run_entry
from tests.store_support import queue_store, wiki_index, wiki_store

RAW = "raw"
WIKI = "wiki"


def _import_pipeline() -> None:
    """Import everything the phases call, so the guard sees no import-time reads."""
    import athenaeum.corrections
    import athenaeum.librarian
    import athenaeum.mcp_server
    import athenaeum.pending_merges
    import athenaeum.retire
    import athenaeum.storage  # noqa: F401


@contextmanager
def _held(root: Path, config: dict[str, Any]) -> Iterator[Any]:
    """Open the facade of *root* and keep it alive for the whole phase."""
    from athenaeum.request_context import acting_as
    from athenaeum.storage import open_facade

    with acting_as(_caller()):
        store = open_facade(config, root, create=True)
    yield store


def intake(root: Path, config: dict[str, Any], guard: Guard) -> str | None:
    """``remember`` plus a raw file dropped by something else, adopted through the facade."""
    _import_pipeline()
    from athenaeum.remember import remember_write
    from athenaeum.request_context import acting_as

    def go(store: Any) -> None:
        with acting_as(_caller()):
            remember_write(
                facade_for(root, config),
                "Riley prefers terse status updates.",
                "e2e-session",
                config=config,
            )
            store.raw.put(
                "dropped/20261101T120000Z-aabbccdd.md", b"---\nsource: drop\n---\nDropped fact.\n"
            )
            store.raw.adopt()

    with _held(root, config) as store, guard.active():
        return run_entry(lambda: go(store))


def compile_(root: Path, config: dict[str, Any], guard: Guard) -> str | None:
    """One librarian pass over the store (athenaeum#3219: refuses a store with no ``.git``)."""
    _import_pipeline()
    import anthropic
    import pytest

    from athenaeum import librarian
    from athenaeum.request_context import acting_as

    if root.is_dir():  # the run reads its settings from the store's own file
        (root / WIKI).mkdir(exist_ok=True)
        (root / "athenaeum.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    def go(store: Any) -> None:
        with acting_as(_caller()):
            code = librarian.run(
                facade_for(root),
                dry_run=False,
                retire=False,
                push_after_run=False,
                pull_before_run=False,
                live_session_guard=False,
                cache_dir=root.parent / "cache",
            )
            if code != 0:
                raise RuntimeError(f"the run exited {code}")
            if store.raw.list():
                raise RuntimeError("the run left its raw file uncompiled")

    with pytest.MonkeyPatch.context() as patch, _held(root, config) as store:
        # The seeded raw file is a finished page, so the pass calls no model.
        patch.setattr(anthropic, "Anthropic", lambda **_kw: object())
        patch.setenv("ANTHROPIC_API_KEY", "test-fake-key-not-real")
        patch.setenv("ATHENAEUM_LLM_PROVIDER", "api")
        with acting_as(_caller()):
            store.raw.put(
                "sessions/20260101T000000Z-aaaa0001.md",
                b"---\nuid: p-0001\ntype: person\nname: Alice Example\n---\n\nKeeps bees.\n",
            )
        with guard.active():
            return run_entry(lambda: go(store))


def merge(root: Path, config: dict[str, Any], guard: Guard) -> str | None:
    """Propose a merge, then resolve it."""
    _import_pipeline()
    from athenaeum.merge_resolution import resolve_merge
    from athenaeum.pending_merges import write_pending_merge
    from athenaeum.request_context import acting_as

    def go(store: Any) -> None:
        merges = root / WIKI / "_pending_merges.md"
        with acting_as(_caller()):
            write_pending_merge(
                merges, store=queue_store(merges),
                merge_target_name="riley",
                sources=["riley-a.md", "riley-b.md"],
                rationale="same person",
                draft_merged_body="Riley.",
                confidence=0.9,
            )
            resolve_merge(merges, "unused", "reject", store=store)

    with _held(root, config) as store, guard.active():
        return run_entry(lambda: go(store))


def corrections(root: Path, config: dict[str, Any], guard: Guard) -> str | None:
    """Apply a corrections batch dropped in the raw tree."""
    _import_pipeline()
    from athenaeum.corrections import run_correction_phase
    from athenaeum.request_context import acting_as
    from athenaeum.storage import content_reader_for

    def go(store: Any) -> None:
        with acting_as(_caller()):
            run_correction_phase(
                raw_store=store,
                wiki_store=store,
                knowledge_store=store,
                index=wiki_index(root / WIKI, reader=content_reader_for(root, config)),
                config=config,
                escalate_one=lambda *_: False,
            )

    with _held(root, config) as store, guard.active():
        return run_entry(lambda: go(store))


def retire(root: Path, config: dict[str, Any], guard: Guard) -> str | None:
    """Retire raw that has been compiled."""
    _import_pipeline()
    from athenaeum.request_context import acting_as
    from athenaeum.retire import run_retire_pass
    from athenaeum.storage import facade_for

    def go() -> None:
        with acting_as(_caller()):
            run_retire_pass([], facade_for(root, config), config=config)

    with _held(root, config), guard.active():
        return run_entry(go)


def recall(root: Path, config: dict[str, Any], guard: Guard) -> str | None:
    """Recall over the compiled wiki."""
    _import_pipeline()
    from athenaeum.recall_service import recall_search
    from athenaeum.request_context import acting_as

    def go() -> None:
        with acting_as(_caller()):
            recall_search(
                wiki_store(root / WIKI), "Riley", config=config, cache_dir=root.parent / "cache"
            )

    with _held(root, config), guard.active():
        return run_entry(go)


def _caller() -> Any:
    from tests.storage_wave.support import test_caller

    return test_caller()


PHASES = {
    "intake": intake,
    "compile": compile_,
    "merge": merge,
    "corrections": corrections,
    "retire": retire,
    "recall": recall,
}
