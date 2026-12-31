# SPDX-License-Identifier: Apache-2.0
"""A command that acts by the private rules stops when athenaeum.yaml lost them (athenaeum#4552).

Which types and labels are private is in the settings only. Every name here is invented."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from athenaeum.cli import main
from athenaeum.config_core import UnusableConfig
from athenaeum.raw_access import raw_files_shown
from athenaeum.storage import IndexedSurface, facade_for, load_config, write_raw_intake
from athenaeum.storage.local import SETTINGS_RECORD_RELPATH, settings_record
from tests.privacy_support import VAULT_ADAPTER, note, opened, page, seed
from tests.test_page_rules import LABEL_RULE

ADA, KIT = "aaaa0001-ada.md", "bbbb0001-ada.md"
WORDS = "Public words. " * 3000
COMMANDS = {
    "move": ["storage", "move-private", "--apply"],
    "move-dry-run": ["storage", "move-private"],
    "move-type": ["storage", "move-type", "person", "--to", "vault", "--apply"],
    "scan": ["status", "--scan"],
    "doctor": ["doctor"],
    "candidates": ["recompile", "candidates"],
    "plan": ["recompile", "plan", "--uid", "aaaa0001"],
    "apply": ["recompile", "apply", "--uid", "aaaa0001"],
    "undo": ["recompile", "undo", "deadbeef"],
    "restore": ["drops", "restore", "sessions/x.md"],
    "release": ["quarantine", "release", "--id", "x", "--apply"],
    "requeue": ["quarantine", "requeue", "--apply"],
    "rename": ["entity", "rename", "--uid", "aaaa0001", "--name", "Lichen", "--apply"],
    "holds": ["privacy", "holds"],
    "settle": ["privacy", "settle"],
    "scrub": ["privacy", "scrub", "--apply"],
    "dedupe": ["dedupe", "persons", "--apply"],
    "fold": ["decisions", "propose-fold", "--into", ADA, "--source", KIT, "--rationale", "one",
             "--apply"],
    "run": ["run"],
}  # fmt: skip


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    config = {
        "storage": {
            "history": "git",
            "adapters": VAULT_ADAPTER,
            "routes": [{"page_type": "person", "to": ["vault"]}],
        },
        "privacy": {"rules": [LABEL_RULE]},
    }
    pages = {
        ADA: page("aaaa0001", "person", "Ada Quill", WORDS),
        KIT: page("bbbb0001", "person", "Ada Q"),
    }
    path = seed(tmp_path / "k", config, pages=pages)
    note(path, 0, "---\ntype: person\nname: Bo Ash\n---\n\nzzprivate\n")
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "settings"]):
        subprocess.run(["git", "-C", str(path), *args], check=True)
    return path


def _lose(root: Path, how: str) -> None:
    path = root / "athenaeum.yaml"
    path.unlink() if how == "gone" else path.write_text("" if how == "empty" else "storage:\n")


def _files(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.parts and path.name != ".athenaeum.lock"
    }


@pytest.mark.parametrize("how", ["empty", "cut", "gone"])
@pytest.mark.parametrize("command", COMMANDS)
def test_a_command_stops_when_the_settings_are_lost(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    command: str,
    how: str,
) -> None:
    def no_model(**_kwargs: Any) -> Any:
        raise AssertionError("a model was asked without the rules")

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    monkeypatch.setattr("anthropic.Anthropic", no_model)
    _lose(root, how)
    before = _files(root)
    where = "--knowledge-root" if command == "run" else "--path"
    try:
        code = main([*COMMANDS[command], where, str(root)])
    except SystemExit as exc:
        code = int(exc.code or 0)
    said = capsys.readouterr()

    assert code != 0
    assert "had settings" in said.out + said.err
    assert _files(root) == before


@pytest.mark.parametrize("how", ["empty", "cut", "gone"])
def test_no_raw_note_is_shown_when_the_settings_are_lost(root: Path, how: str) -> None:
    raw = root / "raw" / "sessions"
    (name,) = (each.name for each in raw.iterdir())
    folders = [IndexedSurface("sessions", raw, intake=True)]
    _lose(root, how)
    config = load_config(root)

    shown = raw_files_shown(facade_for(root, config), config, folders)

    assert shown is not None and not shown(f"sessions/{name}") and shown(ADA)


@pytest.mark.parametrize("how", ["empty", "cut", "gone"])
@pytest.mark.parametrize("private_by", ["rule", "type"])
def test_a_note_no_run_has_seen_is_not_shown_when_the_settings_are_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_by: str, how: str
) -> None:
    """A store without git history and without a page: the note itself leaves the mark."""
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    config: dict[str, Any] = {"storage": {"history": "none", "adapters": VAULT_ADAPTER}}
    if private_by == "rule":
        config["privacy"] = {"rules": [LABEL_RULE]}
    else:
        config["storage"]["routes"] = [{"page_type": "person", "to": ["vault"]}]
    root = seed(tmp_path / "k", config, pages={})
    raw = root / "raw" / "sessions"
    says = "access: personal" if private_by == "rule" else "type: person"
    with opened(root):
        name = write_raw_intake(raw, f"---\n{says}\n---\n\nzzprivate\n").name
    _lose(root, how)

    lost = load_config(root)

    assert isinstance(lost, UnusableConfig)
    folders = [IndexedSurface("sessions", raw, intake=True)]
    shown = raw_files_shown(facade_for(root, lost), lost, folders)
    assert shown is not None and not shown(f"sessions/{name}")


def _no_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    config = {
        "storage": {"history": "none", "adapters": VAULT_ADAPTER},
        "privacy": {"rules": [LABEL_RULE]},
    }
    root = seed(tmp_path / "k", config, pages={})
    return root, (root / "athenaeum.yaml").read_text(encoding="utf-8")


@pytest.mark.parametrize("how", ["empty", "cut", "gone"])
def test_a_first_note_after_the_loss_records_no_store_without_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    root, settings = _no_git(tmp_path, monkeypatch)
    record = root / SETTINGS_RECORD_RELPATH
    _lose(root, how)
    with opened(root):
        write_raw_intake(root / "raw" / "sessions", "A first note.\n")
    assert not record.exists()

    # The settings are back, and the next note records them.
    (root / "athenaeum.yaml").write_text(settings, encoding="utf-8")
    with opened(root):
        write_raw_intake(root / "raw" / "sessions", "A second note.\n")
    assert settings_record(root) == {"privacy", "privacy.rules", "storage"}
    _lose(root, how)
    assert isinstance(load_config(root), UnusableConfig)


_SERVER = """
import sys, time
from pathlib import Path
from athenaeum.storage import write_raw_intake
from tests.privacy_support import opened
root, go = Path(sys.argv[1]), Path(sys.argv[2])
with opened(root):
    print("ready", flush=True)
    while not go.exists():
        time.sleep(0.001)
    write_raw_intake(root / "raw" / "sessions", "A note.\\n")
"""


def test_two_processes_that_write_their_first_note_at_once_make_one_whole_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _settings = _no_git(tmp_path, monkeypatch)
    go = tmp_path / "go"
    here = Path(__file__).resolve().parents[1]
    argv = [sys.executable, "-c", _SERVER, str(root), str(go)]
    both = [
        subprocess.Popen(argv, cwd=here, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(2)
    ]
    for each in both:
        assert each.stdout is not None and each.stdout.readline() == "ready\n"
    go.touch()
    said = [each.communicate()[1] for each in both]

    assert [each.returncode for each in both] == [0, 0], said
    assert len(list((root / "raw" / "sessions").glob("*.md"))) == 2
    assert settings_record(root) == {"privacy", "privacy.rules", "storage"}
    folder = (root / SETTINGS_RECORD_RELPATH).parent
    assert [path.name for path in folder.iterdir()] == ["settings-seen"]  # no half-written file


def test_a_note_in_a_store_with_git_makes_no_record(root: Path) -> None:
    """There the committed settings say it, and a commit would hold the record alone."""
    with opened(root):
        write_raw_intake(root / "raw" / "sessions", "A note.\n")
    assert not (root / SETTINGS_RECORD_RELPATH).exists()
    _lose(root, "empty")
    assert isinstance(load_config(root), UnusableConfig)
