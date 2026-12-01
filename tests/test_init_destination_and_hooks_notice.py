# SPDX-License-Identifier: Apache-2.0
"""``athenaeum init``: destinations are checked before anything is created, and a git
history prints the notice that hooks and commit signing are skipped by default."""

from __future__ import annotations

from pathlib import Path

import pytest

from athenaeum.cli import main as cli_main

_NOTICE_MARKER = "Git hooks and commit signing are skipped"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ATHENAEUM_GIT_HOOKS_AND_SIGNING", raising=False)


@pytest.mark.parametrize(
    ("flag", "dest_flag", "what"),
    [
        ("--with-templates", "--templates-dest", "templates"),
        ("--with-rules", "--rules-dest", "rules"),
    ],
)
@pytest.mark.parametrize("relative", ["my-dest", ".git/dest"])
def test_a_bad_destination_stops_init_before_the_knowledge_directory_exists(
    tmp_path: Path, flag: str, dest_flag: str, what: str, relative: str
) -> None:
    root = tmp_path / "K"
    with pytest.raises(SystemExit) as excinfo:
        cli_main(["init", "--path", str(root), flag, dest_flag, str(root / relative)])
    message = str(excinfo.value.code)
    assert message.startswith(f"athenaeum init: {what} destination must be outside")
    assert "\n" not in message
    assert not root.exists()


def test_a_bad_destination_is_refused_even_when_the_other_one_is_fine(tmp_path: Path) -> None:
    root = tmp_path / "K"
    with pytest.raises(SystemExit):
        cli_main(
            [
                "init", "--path", str(root),
                "--with-templates", "--templates-dest", str(tmp_path / "out"),
                "--with-rules", "--rules-dest", str(root / "my-rules"),
            ]
        )  # fmt: skip
    assert not root.exists()
    assert not (tmp_path / "out").exists()


def test_destinations_outside_the_root_and_in_its_own_directories_still_work(
    tmp_path: Path,
) -> None:
    root = tmp_path / "K"
    out = tmp_path / "elsewhere"
    rc = cli_main(
        [
            "init", "--path", str(root),
            "--with-templates", "--templates-dest", str(out),
            "--with-rules", "--rules-dest", str(root / "rules" / "mine"),
        ]
    )  # fmt: skip
    assert rc == 0
    assert any(out.iterdir())
    assert any((root / "rules" / "mine").iterdir())


def test_an_ignored_destination_flag_is_not_checked(tmp_path: Path) -> None:
    """Without --with-templates the flag is ignored (with a warning), as before."""
    root = tmp_path / "K"
    rc = cli_main(["init", "--path", str(root), "--templates-dest", str(root / "bad")])
    assert rc == 0
    assert root.is_dir()


def test_git_history_prints_the_hooks_and_signing_notice_after_the_success_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli_main(["init", "--path", str(tmp_path / "K")]) == 0
    out = capsys.readouterr().out
    assert _NOTICE_MARKER in out
    assert out.index("Initialized knowledge directory") < out.index(_NOTICE_MARKER)
    assert "storage.git.hooks_and_signing: true" in out
    assert "ATHENAEUM_GIT_HOOKS_AND_SIGNING=1" in out
    assert "/blob/main/docs/guides/git-hooks-and-signing.md" in out


def test_no_history_prints_no_notice(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli_main(["init", "--path", str(tmp_path / "K"), "--no-history"]) == 0
    captured = capsys.readouterr()
    assert _NOTICE_MARKER not in captured.out + captured.err


def test_the_notice_is_left_out_when_the_opt_in_is_already_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("ATHENAEUM_GIT_HOOKS_AND_SIGNING", "1")
    assert cli_main(["init", "--path", str(tmp_path / "K")]) == 0
    assert _NOTICE_MARKER not in capsys.readouterr().out
