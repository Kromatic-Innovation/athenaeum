# SPDX-License-Identifier: Apache-2.0
"""What a fold of contact records carries stays in the private place (athenaeum#4556).

Every person, organisation and address here is invented."""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from athenaeum import pii
from athenaeum.cli import main
from athenaeum.recall_service import REMOTE_CALL
from athenaeum.storage import load_config
from tests.privacy_support import MAPPED, PERSON_UID, Model, compile_store, note, opened, page, seed
from tests.test_fold_keeps_all_4556 import (
    ADA,
    GONE,
    KIT,
    OTHER,
    STAYS,
    approve_merge,
    record,
)
from tests.test_page_rules import LABEL_RULE, holding, move

#: One word for every part of a record a fold carries, and values written together.
ROLE, SECTION, REASON, TEXT, LOST = "zzrole", "zzsection", "zzreason", "zztext", "zzlost"
THIRD, PAIR = "bo@moss.example.com", "+1 415 555 0134+1 415 555 0135"
SAID = [ROLE, SECTION, REASON, TEXT, LOST, THIRD, "555 0134", "555 0135"]


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ATHENAEUM_CACHE_DIR", str(tmp_path / "cache"))
    config = yaml.safe_load(yaml.safe_dump(MAPPED))
    config["storage"]["history"] = "git"
    config["privacy"] = {
        "rules": [LABEL_RULE],
        "labels": {
            "key": "access",
            "order": ["internal", "personal"],
            "unlabelled": "internal",
            "private_part": {"store": "vault"},
        },
    }
    pages = {
        STAYS: page(PERSON_UID, "person", "Ada Quill"),
        GONE: page(OTHER, "person", "Ada Q"),
    }
    path = seed(tmp_path / "k", config, pages=pages)
    (path / "vault").mkdir(exist_ok=True)
    (path / ".gitignore").write_text("vault/\n", encoding="utf-8")
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "start"]):
        subprocess.run(["git", "-C", str(path), *args], check=True)
    record(path, "ada.md", PERSON_UID, "Hers.\n", emails=[ADA], role="author")
    record(
        path, "kit.md", OTHER, f"By hand: {TEXT}, ask {THIRD} or {PAIR}.\n",
        emails=[KIT], role=ROLE, tags=[LOST], sections={"notes": {"first": {"text": SECTION}}},
        do_not_email={"value": True, "reason": REASON, "date": "2024-01-02"},
    )  # fmt: skip
    return path


class Asked(Model):
    """The scripted model, with what it was asked."""

    def respond(self, params: dict[str, Any]) -> str:
        self.prompts = getattr(self, "prompts", "") + repr(params)
        return super().respond(params)


def _public(root: Path) -> dict[str, set[str]]:
    """The words of the record that are outside the private place, and where. What `undo`
    keeps of files that were removed is private to the user and in no commit."""
    found = {word: {f for f in holding(root, word) if not f.startswith("vault/")} for word in SAID}
    history = subprocess.run(
        ["git", "-C", str(root), "log", "--all", "-p"], capture_output=True, text=True, check=True
    ).stdout
    cache = root.parent / "cache"
    for word in SAID:
        found[word] |= {"a commit"} if word in history else set()
        kept = holding(cache, word) if cache.is_dir() else set()
        assert all((cache / f).stat().st_mode & 0o077 == 0 for f in kept)
        found[word] |= {f"cache/{f}" for f in kept if not f.startswith("undo/")}
    return {word: places for word, places in found.items() if places}


def _read(root: Path, uid: str, *, remote: bool) -> str:
    """What a caller without the right to private details is told."""
    token = REMOTE_CALL.set(remote)
    try:
        with opened(root) as store:
            return repr(
                pii.read_entity(
                    store, load_config(root), uid, reader=store.content_reader(),
                    surface_class="pii", include_excluded=False,
                )  # fmt: skip
            )
    finally:
        REMOTE_CALL.reset(token)


@pytest.mark.parametrize("batch", [False, True], ids=["live", "batch"])
@pytest.mark.parametrize("private_page", [False, True], ids=["public-page", "page-went-private"])
def test_what_a_fold_carries_reaches_no_public_place(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    private_page: bool,
    batch: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    # Why somebody may not be mailed is told to everybody, before a fold and after it.
    for remote in (False, True):
        told = _read(root, OTHER, remote=remote)
        assert [word for word in SAID if word in told] == [REASON]
    approve_merge(root)
    kept = (root / "vault" / "ada.md").read_text(encoding="utf-8")
    assert f"## From the contact record of {OTHER}, folded on" in kept
    assert all(word in kept for word in SAID)

    if private_page:
        text = (root / "wiki" / STAYS).read_text(encoding="utf-8")
        (root / "wiki" / STAYS).write_text(
            text.replace("type: person\n", "type: person\naccess: personal\n"), encoding="utf-8"
        )
        move(root)
        assert not (root / "wiki" / STAYS).exists()
    note(root, 0, "Ada Quill opened a school.\n")
    model = Asked({})
    for _ in range(2):
        compile_store(root, model, monkeypatch, batch=batch)
    for argv in (["decisions", "list"], ["status"], ["doctor"]):
        main([*argv, "--path", str(root)])
    shown = capsys.readouterr()
    for remote in (False, True):
        told = _read(root, PERSON_UID, remote=remote)
        assert [word for word in SAID if word in told] == ([] if private_page else [REASON])

    assert _public(root) == {}
    assert not [word for word in SAID if word in shown.out + shown.err]
    assert not [word for word in SAID if word in caplog.text]
    assert not [word for word in SAID if word in model.prompts]
    assert (root / "vault" / "ada.md").read_text(encoding="utf-8").count(TEXT) == 1
