# SPDX-License-Identifier: Apache-2.0
"""Planning logic of ``scripts/backfill_github_releases.py`` (athenaeum#3363).

No network and no git: tag, release and changelog inputs are stubbed.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "backfill_github_releases.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("backfill_github_releases", SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # @dataclass resolves annotations via sys.modules
    spec.loader.exec_module(mod)
    return mod


bf = _load()

CHANGELOG = "# Changelog\n\n## [Unreleased]\n\n## [0.3.0] - 2026-01-03\n\nnew thing\n"
ARCHIVE = "# Archive\n\n## [0.2.0] - 2026-01-02\n\nold thing\n\n## [0.1.0] - 2026-01-01\n\nfirst\n"


def _plan(**over: Any) -> dict[str, Any]:
    kwargs: dict[str, Any] = dict(
        tags=["v0.3.0", "v0.2.0", "v0.1.5", "v0.1.0", "not-a-version", "v0.10.0"],
        released={"v0.1.0"},
        changelog_text=CHANGELOG,
        archive_text=ARCHIVE,
        tag_messages={"v0.1.5": "Hotfix tag\n\nannotated body\n"},
    )
    kwargs.update(over)
    return {p.tag: p for p in bf.plan_backfill(**kwargs)}


def test_released_tag_is_skipped_and_non_version_tags_are_ignored() -> None:
    plan = _plan()
    assert plan["v0.1.0"].action == "skip"
    assert "not-a-version" not in plan


def test_source_precedence_changelog_then_archive_then_tag_message_then_link() -> None:
    plan = _plan()
    assert (plan["v0.3.0"].source, "new thing" in plan["v0.3.0"].body) == ("changelog", True)
    assert (plan["v0.2.0"].source, "old thing" in plan["v0.2.0"].body) == ("archive", True)
    assert plan["v0.1.5"].source == "tag-message"
    assert "annotated body" in plan["v0.1.5"].body
    assert plan["v0.10.0"].source == "link-fallback"
    assert "CHANGELOG.md" in plan["v0.10.0"].body


def test_plan_is_ordered_oldest_version_first_numerically() -> None:
    order = [
        p.tag
        for p in bf.plan_backfill(
            tags=["v0.10.0", "v0.2.0", "v0.9.0"],
            released=set(),
            changelog_text="",
            archive_text="",
            tag_messages={},
        )
    ]
    assert order == ["v0.2.0", "v0.9.0", "v0.10.0"]


def test_rerun_after_everything_is_released_creates_nothing() -> None:
    tags = ["v0.3.0", "v0.2.0", "v0.1.5"]
    plan = bf.plan_backfill(
        tags=tags,
        released=set(tags),
        changelog_text=CHANGELOG,
        archive_text=ARCHIVE,
        tag_messages={},
    )
    assert [p.action for p in plan] == ["skip"] * 3


def test_oversized_tag_message_is_cut_to_the_guard() -> None:
    long = "\n".join(f"line {i}" for i in range(500))
    plan = _plan(tag_messages={"v0.1.5": long}, max_chars=300)
    body = plan["v0.1.5"].body
    assert len(body) <= 300
    assert "truncated" in body and "v0.1.5" in body


def test_oversized_changelog_section_goes_through_the_extract_guard() -> None:
    big = "# C\n\n## [0.3.0] - x\n\n" + "\n".join("y" * 50 for _ in range(100)) + "\n"
    plan = _plan(changelog_text=big, max_chars=1000)
    assert len(plan["v0.3.0"].body) <= 1000
    assert "truncated" in plan["v0.3.0"].body


def test_real_early_sections_are_found_in_the_archive() -> None:
    changelog = (REPO_ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    archive = (REPO_ROOT / "CHANGELOG-archive.md").read_text(encoding="utf-8")
    early = [
        "v0.2.0", "v0.2.2", "v0.2.3", "v0.3.0", "v0.3.1",
        "v0.4.0", "v0.4.1", "v0.5.0", "v0.6.0", "v0.6.1",
    ]  # fmt: skip
    plan = bf.plan_backfill(
        tags=early,
        released=set(),
        changelog_text=changelog,
        archive_text=archive,
        tag_messages={},
    )
    assert {p.source for p in plan} == {"archive"}


def test_default_is_dry_run_and_creates_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setattr(bf, "list_tags", lambda: ["v0.3.0", "v0.2.0"])
    monkeypatch.setattr(bf, "list_released", lambda repo: {"v0.3.0"})
    monkeypatch.setattr(bf, "annotated_messages", lambda tags: {})
    created: list[Any] = []
    monkeypatch.setattr(bf, "create_release", lambda repo, item, *a, **k: created.append(item))
    cl = tmp_path / "CHANGELOG.md"
    cl.write_text(CHANGELOG, encoding="utf-8")
    ar = tmp_path / "CHANGELOG-archive.md"
    ar.write_text(ARCHIVE, encoding="utf-8")
    argv = ["--changelog", str(cl), "--archive", str(ar)]

    assert bf.main(argv) == 0
    assert created == []
    assert "would create  v0.2.0" in capsys.readouterr().out

    assert bf.main([*argv, "--apply", "--dry-run"]) == 0
    assert created == []

    assert bf.main([*argv, "--apply"]) == 0
    assert [i.tag for i in created] == ["v0.2.0"]


def test_create_release_command_shape() -> None:
    seen: list[list[str]] = []
    bf.create_release(
        "o/r",
        bf.Planned("v0.2.0", "create", "archive", "body\n"),
        runner=lambda cmd, check: seen.append(cmd),
    )
    cmd = seen[0]
    assert cmd[:4] == ["gh", "release", "create", "v0.2.0"]
    assert "--verify-tag" in cmd and "--latest=false" in cmd and "--notes-file" in cmd
