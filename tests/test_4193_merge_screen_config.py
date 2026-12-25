# SPDX-License-Identifier: Apache-2.0
"""The first-tier merge screen reads its configuration (athenaeum#4193)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from athenaeum import (
    cluster_comparator,
    librarian,
    reasoning_screens,
    reasoning_tiers,
    wiki_dedupe,
)
from athenaeum.models import TokenUsage
from athenaeum.reasoning_tiers import (
    T1_SCREEN_VERSION,
    load_authority_manifest_for_pipeline,
)
from tests.test_wiki_dedupe import _run_pass, _seed_identical_pages
from tests.test_wiki_dedupe_t1_wiring import _T1_ON, _client

_OPENER: Any = None


@pytest.fixture(autouse=True)
def _store_opener(open_test_store: Any) -> Iterator[None]:
    global _OPENER
    _OPENER = open_test_store
    yield
    _OPENER = None


@pytest.mark.parametrize("via", ["env", "config"])
def test_the_screen_loads_a_manifest_at_the_configured_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via: str
) -> None:
    root = _seed_identical_pages(tmp_path, n=2)
    custom = tmp_path / "elsewhere" / "sources.yaml"  # outside the store
    custom.parent.mkdir()
    custom.write_text(
        "version: 1\nsources:\n  - slug: deploy-steps\n"
        "    source: skills/deploy.md\n    location: skills/deploy.md\n"
        "    kind: skill\n    topics: [deploying]\n",
        encoding="utf-8",
    )
    config: dict[str, Any] = dict(_T1_ON["librarian"])
    if via == "env":
        monkeypatch.setenv("ATHENAEUM_AUTHORITY_MANIFEST", str(custom))
    else:
        config["authority_manifest_path"] = str(custom)

    seen: list[Any] = []
    real = load_authority_manifest_for_pipeline

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(real(*args, **kwargs))
        return seen[-1]

    monkeypatch.setattr(reasoning_tiers, "load_authority_manifest_for_pipeline", spy)
    _run_pass(root, config={"librarian": config}, client=_client("pass_up"))

    assert seen and seen[0].sources


def _log_path(root: Path) -> Path:
    return root / "wiki" / reasoning_tiers.REASONING_TIER_LOG_FILENAME


def _rows(root: Path) -> list[dict[str, Any]]:
    return [
        json.loads(line)
        for line in _log_path(root).read_text(encoding="utf-8").splitlines()
    ]


def test_an_old_reject_is_screened_again_once(tmp_path: Path) -> None:
    root = _seed_identical_pages(tmp_path, n=2)
    _run_pass(root, config=_T1_ON, client=_client("reject"))
    (row,) = _rows(root)
    assert row["screen_version"] == T1_SCREEN_VERSION
    del row["screen_version"]  # as logged before the version existed
    _log_path(root).write_text(json.dumps(row) + "\n", encoding="utf-8")

    again = _client("reject")
    results = _run_pass(root, config=_T1_ON, client=again)

    assert again.messages.create.call_count == 2  # Gate 2 redo + one screen
    assert results[0]["action"] == "t1-rejected"
    third = _client("reject")
    assert _run_pass(root, config=_T1_ON, client=third) == []
    assert third.messages.create.call_count == 0


def test_the_screen_version_is_bumped_with_the_prompt() -> None:
    digest = hashlib.sha256(reasoning_tiers.T1_SYSTEM_PROMPT.encode()).hexdigest()
    assert (T1_SCREEN_VERSION, digest[:16]) == (2, "2eaf664c0f744f53")


def _add_folded_page(root: Path, source: Path, meta: str) -> Path:
    text = source.read_text(encoding="utf-8")
    path = source.with_name("folded-copy.md")
    path.write_text(text.replace("---\n", f"---\n{meta}\n", 1), encoding="utf-8")
    return path


def _candidates(root: Path, reader: Any) -> list[str]:
    found = wiki_dedupe.discover_wiki_dedupe_candidates(_OPENER(root), reader=reader)
    return sorted(Path(c.path).name for c in found)


@pytest.mark.parametrize(
    "meta",
    ["status: folded", "status: contradiction-flagged\nfolded_into: the-survivor"],
)
def test_a_folded_page_is_not_a_candidate_and_is_never_compared(
    tmp_path: Path, meta: str, content_reader
) -> None:
    root = _seed_identical_pages(tmp_path, n=1)
    (live,) = sorted((root / "wiki").glob("*.md"))
    _add_folded_page(root, live, meta)

    assert _candidates(root, content_reader) == [live.name]
    client = _client("pass_up")
    assert _run_pass(root, config=_T1_ON, client=client) == []
    assert client.messages.create.call_count == 0


def test_a_page_with_another_folded_into_it_stays_a_candidate(
    tmp_path: Path, content_reader
) -> None:
    root = _seed_identical_pages(tmp_path, n=1)
    (live,) = sorted((root / "wiki").glob("*.md"))
    live.write_text(
        live.read_text(encoding="utf-8").replace(
            "---\n", "---\nfolded_sources: [the-other]\n", 1
        ),
        encoding="utf-8",
    )

    assert _candidates(root, content_reader) == [live.name]


def test_a_tombstone_drop_has_its_own_action_and_logs_no_reject(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _seed_identical_pages(tmp_path, n=2)
    target, *_ = sorted((root / "wiki").glob("*.md"))
    real = wiki_dedupe.record_comparison

    def fold_meanwhile(*args: Any, **kwargs: Any) -> Any:
        record = real(*args, **kwargs)
        target.write_text(
            target.read_text(encoding="utf-8").replace(
                "---\n", "---\nstatus: folded\n", 1
            ),
            encoding="utf-8",
        )
        return record

    monkeypatch.setattr(wiki_dedupe, "record_comparison", fold_meanwhile)
    client = _client("reject")
    results = _run_pass(root, config=_T1_ON, client=client)

    assert [r["action"] for r in results] == ["tombstone-dropped"]
    assert client.messages.create.call_count == 1  # Gate 2 only
    assert not _log_path(root).exists()


def test_a_new_screen_version_reopens_the_dedup_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ctx = SimpleNamespace(_wiki_inputs="same-wiki")
    before = librarian._phase_inputs(ctx, "wiki-dedup")
    other = librarian._phase_inputs(ctx, "signal-mining")

    monkeypatch.setattr(reasoning_tiers, "T1_SCREEN_VERSION", T1_SCREEN_VERSION + 1)

    assert librarian._phase_inputs(ctx, "wiki-dedup") != before
    assert librarian._phase_inputs(ctx, "signal-mining") == other


@pytest.mark.parametrize("how", ["call-fails", "spend-ceiling", "unreadable"])
def test_an_old_reject_stands_until_the_new_screen_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    root = _seed_identical_pages(tmp_path, n=2)
    _run_pass(root, config=_T1_ON, client=_client("reject"))
    (row,) = _rows(root)
    del row["screen_version"]
    _log_path(root).write_text(json.dumps(row) + "\n", encoding="utf-8")

    client = _client("reject")
    stop: dict[str, Any] = {}
    with monkeypatch.context() as patched:
        if how == "call-fails":
            gate2, _t1 = list(client.messages.create.side_effect)[:2]
            client.messages.create.side_effect = [gate2, RuntimeError("down")]
        elif how == "unreadable":
            gate2, _t1 = list(client.messages.create.side_effect)[:2]
            garbage = SimpleNamespace(
                content=[SimpleNamespace(type="text", text="no idea")]
            )
            client.messages.create.side_effect = [gate2, garbage]
        else:
            tripped = SimpleNamespace(ceiling_tripped=lambda *a, **k: "usd")
            patched.setattr(reasoning_screens, "spend", tripped)
        results = _run_pass(
            root, config=_T1_ON, client=client, usage=TokenUsage(), out_stop=stop
        )

    assert [r["action"] for r in results if r["action"] == "fold-proposal"] == []
    assert stop["t1_rescreen_pending"]
    again = _run_pass(root, config=_T1_ON, client=_client("reject"))
    assert [r["action"] for r in again] == ["t1-rejected"]


def test_the_cluster_screen_reads_the_configured_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []
    monkeypatch.setattr(
        cluster_comparator,
        "load_authority_manifest_for_pipeline",
        lambda store, **kwargs: seen.append(kwargs.get("config")),
    )
    config = {"librarian": {"reasoning_tier_auditing_enabled": True}}
    screen = cluster_comparator.ClusterScreenContext(
        store=None,  # type: ignore[arg-type]
        client=None,
        provider="anthropic",
        dry_run=False,
        merge_target_name="x",
    )

    cluster_comparator.run_cluster_comparator(
        [], None, config=config, screen=screen
    )

    assert seen == [config]
