# SPDX-License-Identifier: Apache-2.0
"""One answer pass parses a large queue file once, not once per answer."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from athenaeum import decision_answers, pending_merges
from athenaeum.cli import main
from athenaeum.pending_merges import _make_id, parse_pending_merges, render_block
from athenaeum.storage import loading

ARCHIVED = 2000
ANSWERS = 200
OPEN = 20


def _block(i: int, sources: list[str]) -> tuple[str, str]:
    name = f"Target {i}"
    block = render_block(
        merge_target_name=name,
        sources=sources,
        rationale="two notes",
        draft_merged_body=f"# Target {i}\n\nText.",
        confidence=0.5,
        created_at="2026-04-20",
    )
    return _make_id(sources, name), block


def _store(root: Path) -> list[str]:
    wiki, answers = root / "wiki", root / "raw" / "answers"
    wiki.mkdir(parents=True)
    answers.mkdir(parents=True)
    (root / "athenaeum.yaml").write_text("librarian:\n  max_runtime: 0\n", encoding="utf-8")
    pages = []
    for i in range(2 * OPEN):
        page = wiki / f"{i:08x}-p{i}.md"
        page.write_text(f"---\nuid: {i:08x}\ntype: concept\nname: P{i}\n---\nx\n", encoding="utf-8")
        pages.append(str(page))
    queued = [_block(i, pages[2 * i : 2 * i + 2]) for i in range(OPEN)]
    old = [_block(1000 + i, [f"/gone/{i}a.md", f"/gone/{i}b.md"]) for i in range(ARCHIVED)]
    for filename, blocks in (
        ("_pending_merges.md", queued),
        ("_pending_merges_archive.md", old),
    ):
        text = "# Pending Merges\n\n" + "\n\n---\n\n".join(b for _, b in blocks) + "\n"
        (wiki / filename).write_text(text, encoding="utf-8")
    ids = [ident for ident, _ in queued] + [ident for ident, _ in old]
    for n, ident in enumerate(ids[:ANSWERS]):
        (answers / f"20260501T{n:06d}Z-merge-{ident}.md").write_text(
            f"---\ndecision_id: '{ident}'\ndecision_type: merge\nverdict: reject\n"
            "resolved_at: '2026-05-01T00:00:00Z'\n---\n",
            encoding="utf-8",
        )
    return ids


def _counting(monkeypatch: pytest.MonkeyPatch, module: Any, name: str) -> list[int]:
    real, seen = getattr(module, name), [0]

    def counted(*args: Any, **kwargs: Any) -> Any:
        seen[0] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(module, name, counted)
    return seen


def test_a_pass_parses_each_merge_block_and_the_config_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "knowledge"
    _store(root)
    blocks = _counting(monkeypatch, pending_merges, "_parse_block_text")
    splits = _counting(monkeypatch, pending_merges, "_split_blocks_text")
    configs = _counting(monkeypatch, loading, "parse_config")

    assert main(["ingest-answers", "--path", str(root)]) == 0

    wiki = root / "wiki"
    assert sum(pm.resolved for pm in parse_pending_merges(wiki / "_pending_merges.md")) == OPEN
    # Every block once, and once more each time a write changes its text.
    assert blocks[0] <= ARCHIVED + 4 * OPEN
    # A file is split again only after it is written.
    assert splits[0] <= 4 * OPEN + 4
    assert configs[0] <= 3


def _daily(root: Path, cache: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """A tick a day after the last one: everything held is tried again."""
    stamp = cache / "answer-pass-stamp.json"
    data = json.loads(stamp.read_text(encoding="utf-8"))
    data["at"] = "2000-01-01T00:00:00Z"
    data.pop("digest", None)
    stamp.write_text(json.dumps(data), encoding="utf-8")
    main(["ingest", "--path", str(root), "--if-triggered"])
    capsys.readouterr()


def test_a_file_refused_for_good_is_judged_again_only_when_something_moves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, cache = tmp_path / "knowledge", tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    ids = _store(root)
    answers = root / "raw" / "answers"
    for path in sorted(answers.glob("*.md"))[1:]:
        path.unlink()
    gone = "0" * 12  # no such proposal
    for stamp, ident, verdict in (
        ("20260502T000000Z", gone, "reject"),
        ("20260502T000001Z", ids[1], "maybe"),  # not a verdict: not final
    ):
        (answers / f"{stamp}-merge-{ident}.md").write_text(
            f"---\ndecision_id: '{ident}'\ndecision_type: merge\nverdict: {verdict}\n"
            "resolved_at: '2026-05-01T00:00:00Z'\n---\n",
            encoding="utf-8",
        )
    main(["ingest", "--path", str(root)])
    capsys.readouterr()
    judged: list[str] = []
    real = decision_answers._apply_loaded_answer

    def judging(store: Any, path: Path, *args: Any, **kwargs: Any) -> Any:
        judged.append(path.name.split("-")[0])
        return real(store, path, *args, **kwargs)

    monkeypatch.setattr(decision_answers, "_apply_loaded_answer", judging)

    _daily(root, cache, capsys)
    first = list(judged)
    _daily(root, cache, capsys)
    # A proposal of that id turns up: its answer is judged again.
    queue = root / "wiki" / "_pending_merges.md"
    block = _block(5000, ["/gone/x.md", "/gone/y.md"])[1]
    queue.write_text(queue.read_text(encoding="utf-8") + f"\n---\n\n{block}\n", encoding="utf-8")
    later, _ = _block(5000, ["/gone/x.md", "/gone/y.md"])
    (answers / f"20260502T000002Z-merge-{later}.md").write_text(
        f"---\ndecision_id: '{later}'\ndecision_type: merge\nverdict: reject\n"
        "resolved_at: '2026-05-01T00:00:00Z'\n---\n",
        encoding="utf-8",
    )
    del judged[:]
    _daily(root, cache, capsys)

    # The applied file is "already resolved" from the first retry on, then left alone.
    assert first == ["20260501T000000Z", "20260502T000001Z"]
    assert judged == ["20260502T000001Z", "20260502T000002Z"]


def test_a_refused_file_is_judged_again_when_its_queue_block_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, cache = tmp_path / "knowledge", tmp_path / "cache"
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(cache))
    _store(root)
    answers = root / "raw" / "answers"
    for path in answers.glob("*.md"):
        path.unlink()
    ident, block = _block(5000, [str(p) for p in sorted((root / "wiki").glob("0*.md"))[:2]])
    (answers / f"20260502T000000Z-merge-{ident}.md").write_text(
        f"---\ndecision_id: '{ident}'\ndecision_type: merge\nverdict: reject\n"
        "resolved_at: '2026-05-01T00:00:00Z'\n---\n",
        encoding="utf-8",
    )
    main(["ingest", "--path", str(root)])
    queue = root / "wiki" / "_pending_merges.md"
    queue.write_text(queue.read_text(encoding="utf-8") + f"\n---\n\n{block}\n", encoding="utf-8")

    _daily(root, cache, capsys)

    [pm] = [p for p in parse_pending_merges(queue) if p.id == ident]
    assert pm.resolved
